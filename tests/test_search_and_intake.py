"""Tests for SQLite FTS5 artifact search, tracker mode toggle, and ticket pull intake."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_tracker_clickup import FakeClickUpServer, _setup_repo
from test_tracker_monday import FakeMondayServer, _setup_monday_repo

from factory_kit.db.models import Project, TrackerLink
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import RepoBoardStore, ingest_all, sync_projects_from_config
from factory_kit.search import search_artifacts
from factory_kit.server import create_app
from factory_kit.tracker_sync import (
    parse_tracker_reference,
    pull_ticket_to_factory,
    set_project_tracker_mode,
)


def test_sqlite_fts5_search_api_and_unchanged_project_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db_url = _setup_repo(tmp_path, monkeypatch)
    store = RepoBoardStore(repo, project_slug="hdxhome")
    store.create_job(
        {
            "id": "028-mcp-photo-import",
            "title": "MCP photo import download first",
            "branch": "factory/028-mcp-photo-import",
            "worktree": ".worktrees/028-mcp-photo-import",
            "stage": "merged",
            "round": 1,
            "idea": None,
            "checks": [],
        }
    )
    spec_path = repo / "factory" / "jobs" / "028-mcp-photo-import" / "spec.md"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(
        "# Photo import\n\nAvoid PostgreSQL deadlock by downloading images before taking property locks.\n",
        encoding="utf-8",
    )
    rev_path = repo / "factory" / "jobs" / "028-mcp-photo-import" / "round-1" / "review-security.md"
    rev_path.parent.mkdir(parents=True, exist_ok=True)
    rev_path.write_text("VERDICT: PASS\nVerified storageState isolation and presigned URL redaction.\n", encoding="utf-8")

    # Verify sync_projects_from_config does not dirty unchanged Project rows
    engine = create_db_engine(db_url)
    init_db(engine)
    with session_scope(engine) as session:
        ingest_all(session)
    with session_scope(engine) as session:
        sync_projects_from_config(session)
        assert not session.dirty

        res = search_artifacts(session, "deadlock", project="hdxhome")
        assert res["backend"] == "fts5"
        assert res["total"] == 1
        assert res["results"][0]["job_id"] == "028-mcp-photo-import"
        assert res["results"][0]["rel_path"] == "spec.md"
        assert "[[deadlock]]" in res["results"][0]["snippet"]

        # Punctuation / hyphenated query should never raise FTS5 syntax error
        res_hyphen = search_artifacts(session, "028-mcp-photo-import")
        assert res_hyphen["backend"] in ("fts5", "like")

    # Verify /api/search endpoint
    app = create_app(database_url=db_url, watch=False, csrf_token="tok-search")
    with TestClient(app) as client:
        r = client.get("/api/search", params={"q": "storageState"})
        assert r.status_code == 200
        body = r.json()
        assert body["total"] == 1
        assert body["results"][0]["rel_path"] == "round-1/review-security.md"

        excluded = client.get("/api/search", params={"q": "storageState", "exclude": "hdxhome"})
        assert excluded.status_code == 200
        assert excluded.json()["total"] == 0


def test_tracker_mode_toggle_cli_and_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, db_url = _setup_repo(tmp_path, monkeypatch)
    engine = create_db_engine(db_url)
    init_db(engine)

    with session_scope(engine) as session:
        ingest_all(session)
        proj = session.execute(select(Project).where(Project.slug == "hdxhome")).scalar_one()
        st = set_project_tracker_mode(session, proj, "manual")
        assert st["sync_mode"] == "manual"
        on_disk = json.loads((repo / "factory" / "config.json").read_text(encoding="utf-8"))
        assert on_disk["tracker"]["sync_mode"] == "manual"

    app = create_app(database_url=db_url, watch=False, csrf_token="tok-mode")
    with TestClient(app) as client:
        unauth = client.post("/api/projects/hdxhome/tracker/mode", json={"sync_mode": "auto"})
        assert unauth.status_code == 403

        ok = client.post(
            "/api/projects/hdxhome/tracker/mode",
            headers={"X-Factory-Token": "tok-mode"},
            json={"sync_mode": "auto"},
        )
        assert ok.status_code == 200
        assert ok.json()["sync_mode"] == "auto"


def test_parse_tracker_reference() -> None:
    assert parse_tracker_reference("https://app.clickup.com/t/z8wf5rnmzg") == (
        "clickup",
        "z8wf5rnmzg",
        "https://app.clickup.com/t/z8wf5rnmzg",
    )
    assert parse_tracker_reference("https://app.clickup.com/t/90182958697/HDX-42") == (
        "clickup",
        "HDX-42",
        "https://app.clickup.com/t/90182958697/HDX-42",
    )
    assert parse_tracker_reference("https://team.monday.com/boards/200100/pulses/5001") == (
        "monday",
        "5001",
        "https://team.monday.com/boards/200100/pulses/5001",
    )
    assert parse_tracker_reference("abc123", provider_hint="clickup") == ("clickup", "abc123", None)


def test_pull_clickup_ticket_creates_linked_job_and_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db_url = _setup_repo(tmp_path, monkeypatch)
    fake = FakeClickUpServer()
    fake.seed_pm_task(
        "cu_pm_42",
        "Prevent double invoice payment",
        "Customer clicked Pay twice.\n\n* * *\n\n## Factory Kit Sync\nOld synced block\n\n* * *\n\n_End of factory-kit sync_",
        status="ready",
    )

    engine = create_db_engine(db_url)
    init_db(engine)

    with httpx.Client(transport=fake.transport()) as client:
        with session_scope(engine) as session:
            ingest_all(session)
            proj = session.execute(select(Project).where(Project.slug == "hdxhome")).scalar_one()

            # Backlog mode
            bl = pull_ticket_to_factory(
                session,
                proj,
                "https://app.clickup.com/t/cu_pm_42",
                mode="backlog",
                http_client=client,
            )
            assert "cu_pm_42" in (repo / "factory" / "backlog.md").read_text(encoding="utf-8")
            assert bl["provider"] == "clickup"

            # Init-job mode creates job + feature.md (without managed block echo) + auto-links external_id
            pulled = pull_ticket_to_factory(
                session,
                proj,
                "https://app.clickup.com/t/cu_pm_42",
                mode="init-job",
                http_client=client,
            )
            job_id = pulled["job_id"]
            assert job_id.startswith("001-")
            feature_text = (repo / "factory" / "jobs" / job_id / "feature.md").read_text(encoding="utf-8")
            assert "Customer clicked Pay twice." in feature_text
            assert "Old synced block" not in feature_text

            link = session.execute(
                select(TrackerLink).where(
                    TrackerLink.project_id == proj.id,
                    TrackerLink.entity_type == "job",
                    TrackerLink.entity_key == job_id,
                )
            ).scalar_one()
            assert link.external_id == "cu_pm_42"


def test_pull_monday_ticket_extracts_pm_updates_and_links_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db_url = _setup_monday_repo(tmp_path, monkeypatch)
    fake = FakeMondayServer()
    fake.seed_pm_item("8888", "Support Japanese webinar captions", "<p>Need JA captions on replay player.</p>")

    engine = create_db_engine(db_url)
    init_db(engine)

    with httpx.Client(transport=fake.transport()) as client:
        with session_scope(engine) as session:
            ingest_all(session)
            proj = session.execute(select(Project).where(Project.slug == "ewebinar")).scalar_one()

            pulled = pull_ticket_to_factory(
                session,
                proj,
                "https://team.monday.com/boards/200100/pulses/8888",
                mode="init-job",
                http_client=client,
            )
            assert pulled["provider"] == "monday"
            assert pulled["external_id"] == "8888"
            job_id = pulled["job_id"]
            feature_text = (repo / "factory" / "jobs" / job_id / "feature.md").read_text(encoding="utf-8")
            assert "Need JA captions on replay player." in feature_text
            assert "https://team.monday.com/boards/200100/pulses/8888" in feature_text

            link = session.execute(
                select(TrackerLink).where(
                    TrackerLink.project_id == proj.id,
                    TrackerLink.entity_type == "job",
                    TrackerLink.entity_key == job_id,
                )
            ).scalar_one()
            assert link.external_id == "8888"
            assert link.provider == "monday"
