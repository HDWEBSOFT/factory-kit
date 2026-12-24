"""Engine and session helpers supporting SQLite (WAL) and PostgreSQL."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from factory_kit.config import get_database_url
from factory_kit.db.models import Base


def create_db_engine(database_url: str | None = None) -> Engine:
    url = database_url or get_database_url()
    connect_args: dict[str, Any] = {}
    if url.startswith("sqlite:///"):
        raw_path = url[len("sqlite:///") :]
        if raw_path != ":memory:":
            Path(raw_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 15.0

    engine = create_engine(
        url,
        connect_args=connect_args,
        pool_pre_ping=True,
        future=True,
    )

    if url.startswith("sqlite:"):
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn: Any, _rec: Any) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA busy_timeout=15000;")
            cursor.close()

    return engine


def _ensure_additive_columns(engine: Engine) -> None:
    insp = inspect(engine)
    if "jobs" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("jobs")}
    missing_runtime = "runtime_json" not in cols
    missing_tracker = "tracker_json" not in cols
    if not (missing_runtime or missing_tracker):
        return
    with engine.begin() as conn:
        if missing_runtime:
            conn.execute(text("ALTER TABLE jobs ADD COLUMN runtime_json TEXT"))
        if missing_tracker:
            conn.execute(text("ALTER TABLE jobs ADD COLUMN tracker_json TEXT"))


def _ensure_sqlite_fts(engine: Engine) -> None:
    if engine.dialect.name != "sqlite":
        return
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS job_artifacts_fts USING fts5(
                        rel_path,
                        content,
                        content='job_artifacts',
                        content_rowid='id',
                        tokenize='unicode61'
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TRIGGER IF NOT EXISTS job_artifacts_ai AFTER INSERT ON job_artifacts BEGIN
                        INSERT INTO job_artifacts_fts(rowid, rel_path, content)
                        VALUES (new.id, new.rel_path, new.content);
                    END
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TRIGGER IF NOT EXISTS job_artifacts_ad AFTER DELETE ON job_artifacts BEGIN
                        INSERT INTO job_artifacts_fts(job_artifacts_fts, rowid, rel_path, content)
                        VALUES ('delete', old.id, old.rel_path, old.content);
                    END
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TRIGGER IF NOT EXISTS job_artifacts_au AFTER UPDATE ON job_artifacts BEGIN
                        INSERT INTO job_artifacts_fts(job_artifacts_fts, rowid, rel_path, content)
                        VALUES ('delete', old.id, old.rel_path, old.content);
                        INSERT INTO job_artifacts_fts(rowid, rel_path, content)
                        VALUES (new.id, new.rel_path, new.content);
                    END
                    """
                )
            )
            art_cnt = conn.execute(text("SELECT count(*) FROM job_artifacts")).scalar_one()
            fts_cnt = conn.execute(text("SELECT count(*) FROM job_artifacts_fts_docsize")).scalar_one()
            if art_cnt > 0 and fts_cnt == 0:
                conn.execute(text("INSERT INTO job_artifacts_fts(job_artifacts_fts) VALUES('rebuild')"))
    except OperationalError:
        # FTS5 may be unavailable on custom SQLite builds; search falls back to LIKE.
        pass


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(engine)
    _ensure_additive_columns(engine)
    _ensure_sqlite_fts(engine)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    factory = make_session_factory(engine)
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
