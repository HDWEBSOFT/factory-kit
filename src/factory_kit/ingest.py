"""File-locked board store helpers and SQLite/Postgres ingestor."""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from factory_kit.config import (
    detect_project,
    load_global_config,
    load_repo_policy,
    utc_now_iso,
    utc_today_str,
)
from factory_kit.db.models import Event, Job, JobArtifact, JobCheck, JobReview, JobTokenUsage, Project, TrackerLink

ACTIVE_STAGES = ("spec", "build", "review", "approve")
WAIT_STAGES = ("spec-review", "needs-human", "pr-open")
ARTIFACT_EXTENSIONS = frozenset({".md", ".log", ".txt", ".json", ".xml"})
MAX_ARTIFACT_DB_BYTES = 512 * 1024
_TRUNCATE_HEAD_BYTES = 128 * 1024
_TRUNCATE_TAIL_BYTES = 384 * 1024


def parse_iso(ts: str) -> dt.datetime | None:
    if not ts:
        return None
    try:
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(ts)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return parsed
    except ValueError:
        return None


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def set_stage(job: dict[str, Any], new_stage: str, now_iso: str) -> tuple[str | None, str]:
    old_stage = job.get("stage")
    now_dt = parse_iso(now_iso)
    if old_stage and old_stage != new_stage:
        entered = parse_iso(str(job.get("stage_entered_at", "")))
        if entered and now_dt:
            elapsed = max(0, int((now_dt - entered).total_seconds()))
            durations = job.setdefault("stage_durations", {})
            durations[old_stage] = int(durations.get(old_stage, 0)) + elapsed
        job["stage_entered_at"] = now_iso
    elif not job.get("stage_entered_at"):
        job["stage_entered_at"] = now_iso
    job["stage"] = new_stage
    return (str(old_stage) if old_stage is not None else None), new_stage


class RepoBoardStore:
    """Thread/process-safe JSON board + events.jsonl store inside one project repo."""

    def __init__(self, root: Path, project_slug: str | None = None) -> None:
        self.root = root.resolve()
        self.factory_dir = self.root / "factory"
        self.board_path = self.factory_dir / "board.json"
        self.events_path = self.factory_dir / "events.jsonl"
        self.lock_path = self.factory_dir / ".board.lock"
        self.project_name = project_slug or self.root.name

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.factory_dir.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _read_board_unlocked(self) -> dict[str, Any]:
        if not self.board_path.exists():
            return {"jobs": []}
        raw = self.board_path.read_text(encoding="utf-8").strip()
        if not raw:
            return {"jobs": []}
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            raise ValueError(f"Invalid board.json schema at {self.board_path}")
        return data

    def _write_board_unlocked(self, data: dict[str, Any]) -> None:
        atomic_write_text(self.board_path, json.dumps(data, indent=2) + "\n")

    def next_job_number(self) -> int:
        with self._locked():
            board = self._read_board_unlocked()
            max_num = 0
            for j in board["jobs"]:
                raw_id = str(j.get("id", ""))
                prefix = raw_id.split("-", 1)[0]
                if prefix.isdigit():
                    max_num = max(max_num, int(prefix))
            return max_num + 1

    def create_job(self, job: dict[str, Any]) -> dict[str, Any]:
        with self._locked():
            board = self._read_board_unlocked()
            if any(j.get("id") == job.get("id") for j in board["jobs"]):
                raise ValueError(f"Job '{job.get('id')}' already exists")
            board["jobs"].append(job)
            self._write_board_unlocked(board)
        self.emit_event(
            job["id"],
            "job.created",
            {"stage": job.get("stage", "spec"), "idea": job.get("idea")},
        )
        return job

    def list_jobs(self) -> list[dict[str, Any]]:
        if not self.board_path.exists():
            return []
        with self._locked():
            return list(self._read_board_unlocked()["jobs"])

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._locked():
            board = self._read_board_unlocked()
            for j in board["jobs"]:
                if j.get("id") == job_id:
                    return j
        raise KeyError(f"Job '{job_id}' not found in {self.board_path}")

    def update_job(self, job_id: str, mutator: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
        with self._locked():
            board = self._read_board_unlocked()
            for idx, j in enumerate(board["jobs"]):
                if j.get("id") == job_id:
                    updated = mutator(j)
                    board["jobs"][idx] = updated
                    self._write_board_unlocked(board)
                    return updated
        raise KeyError(f"Job '{job_id}' not found in {self.board_path}")

    def emit_event(self, job_id: str, event: str, data: dict[str, Any] | None = None, runtime: str = "claude-code") -> None:
        record = {
            "ts": utc_now_iso(),
            "project": self.project_name,
            "job_id": job_id,
            "event": event,
            "agent_runtime": runtime,
            "data": data or {},
        }
        line = json.dumps(record, separators=(",", ":")) + "\n"
        with self._locked():
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(line)


def sync_projects_from_config(session: Session) -> list[Project]:
    cfg = load_global_config()
    now = utc_now_iso()
    projects: list[Project] = []

    for entry in cfg.get("projects", []):
        slug = str(entry.get("slug") or "").strip()
        root_str = str(entry.get("root_path") or "").strip()
        if not slug or not root_str:
            continue
        root = Path(root_str).expanduser().resolve()
        detected = detect_project(root) if root.exists() else {}
        stack = str(entry.get("stack") or detected.get("stack") or "generic")
        forge = str(entry.get("forge") or detected.get("forge") or "manual")
        base_branch = str(entry.get("base_branch") or detected.get("base_branch") or "origin/dev")
        name = str(entry.get("name") or detected.get("name") or slug)
        policy = load_repo_policy(root, stack_hint=stack) if root.exists() else {}

        policy_str = json.dumps(policy)
        proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
        if proj is None:
            proj = Project(
                slug=slug,
                name=name,
                root_path=str(root),
                stack=stack,
                forge=forge,
                base_branch=base_branch,
                policy_json=policy_str,
                created_at=now,
                updated_at=now,
            )
            session.add(proj)
            session.flush()
        else:
            changed = (
                proj.name != name
                or proj.root_path != str(root)
                or proj.stack != stack
                or proj.forge != forge
                or proj.base_branch != base_branch
                or proj.policy_json != policy_str
            )
            if changed:
                proj.name = name
                proj.root_path = str(root)
                proj.stack = stack
                proj.forge = forge
                proj.base_branch = base_branch
                proj.policy_json = policy_str
                proj.updated_at = now
        projects.append(proj)

    return projects


def _compute_durations(raw_job: dict[str, Any]) -> tuple[int | None, int | None]:
    durations = raw_job.get("stage_durations")
    if not isinstance(durations, dict) or not durations:
        return None, None
    active = sum(int(durations.get(s, 0)) for s in ACTIVE_STAGES)
    wait = sum(int(durations.get(s, 0)) for s in WAIT_STAGES)
    return active, wait


def _read_bounded_artifact(path: Path) -> tuple[str, int, float, str, bool]:
    stat = path.stat()
    size_bytes = int(stat.st_size)
    mtime = float(stat.st_mtime)
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) <= MAX_ARTIFACT_DB_BYTES:
        return raw.decode("utf-8", errors="replace"), size_bytes, mtime, digest, False
    head = raw[:_TRUNCATE_HEAD_BYTES].decode("utf-8", errors="replace")
    tail = raw[-_TRUNCATE_TAIL_BYTES:].decode("utf-8", errors="replace")
    omitted = len(raw) - _TRUNCATE_HEAD_BYTES - _TRUNCATE_TAIL_BYTES
    content = f"{head}\n\n... [{omitted} bytes truncated in DB snapshot] ...\n\n{tail}"
    return content, size_bytes, mtime, digest, True


def _ingest_job_artifacts(session: Session, project_root: Path, job_row: Job, now: str) -> int:
    job_dir = (project_root / "factory" / "jobs" / job_row.job_key).resolve()
    if not job_dir.exists() or not job_dir.is_dir():
        return 0

    existing_rows = {
        row.rel_path: row
        for row in session.execute(select(JobArtifact).where(JobArtifact.job_id == job_row.id)).scalars().all()
    }
    upserted = 0
    for path in sorted(job_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in ARTIFACT_EXTENSIONS:
            continue
        try:
            resolved = path.resolve()
            rel_path = resolved.relative_to(job_dir).as_posix()
            stat = resolved.stat()
        except (OSError, ValueError):
            continue
        if rel_path == "usage.json":
            continue

        size_bytes = int(stat.st_size)
        mtime = float(stat.st_mtime)
        current = existing_rows.get(rel_path)
        if current is not None and current.size_bytes == size_bytes and abs(current.mtime - mtime) < 1e-6:
            continue

        try:
            content, size_bytes, mtime, digest, truncated = _read_bounded_artifact(resolved)
        except OSError:
            continue

        if current is None:
            session.add(
                JobArtifact(
                    job_id=job_row.id,
                    rel_path=rel_path,
                    content=content,
                    size_bytes=size_bytes,
                    mtime=mtime,
                    sha256=digest,
                    truncated=truncated,
                    updated_at=now,
                )
            )
        else:
            current.content = content
            current.size_bytes = size_bytes
            current.mtime = mtime
            current.sha256 = digest
            current.truncated = truncated
            current.updated_at = now
        upserted += 1

    return upserted


def _ingest_job_usage(session: Session, project_root: Path, job_row: Job, now: str) -> int:
    usage_path = (project_root / "factory" / "jobs" / job_row.job_key / "usage.json").resolve()
    if not usage_path.exists() or not usage_path.is_file():
        return 0
    try:
        raw = json.loads(usage_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    raw_records = raw.get("records") if isinstance(raw, dict) else None
    if not isinstance(raw_records, list):
        return 0

    existing = {
        row.record_key: row
        for row in session.execute(select(JobTokenUsage).where(JobTokenUsage.job_id == job_row.id)).scalars().all()
    }
    seen_keys: set[str] = set()
    upserted = 0
    for rec in raw_records:
        if not isinstance(rec, dict):
            continue
        rkey = str(rec.get("record_key") or "").strip()
        if not rkey:
            continue
        seen_keys.add(rkey)
        inp = max(0, int(rec.get("input_tokens") or 0))
        cw = max(0, int(rec.get("cache_write_tokens") or 0))
        cr = max(0, int(rec.get("cache_read_tokens") or 0))
        out = max(0, int(rec.get("output_tokens") or 0))
        reasoning = max(0, int(rec.get("reasoning_tokens") or 0))
        total = max(0, int(rec.get("total_tokens") or (inp + cw + cr + out)))
        turns = max(0, int(rec.get("turn_count") or 0))
        cost = round(float(rec.get("estimated_cost_usd") or 0.0), 6)
        cur = existing.get(rkey)
        if cur is None:
            session.add(
                JobTokenUsage(
                    job_id=job_row.id,
                    record_key=rkey,
                    runtime=str(rec.get("runtime") or "unknown"),
                    model=str(rec.get("model") or "unknown"),
                    provider=str(rec.get("provider") or ""),
                    role=str(rec.get("role") or "orchestrator"),
                    round=int(rec.get("round") or 0),
                    session_id=str(rec.get("session_id") or ""),
                    agent_id=str(rec.get("agent_id") or ""),
                    input_tokens=inp,
                    cache_write_tokens=cw,
                    cache_read_tokens=cr,
                    output_tokens=out,
                    reasoning_tokens=reasoning,
                    total_tokens=total,
                    turn_count=turns,
                    estimated_cost_usd=cost,
                    pricing_source=str(rec.get("pricing_source") or "unpriced"),
                    started_at=str(rec["started_at"]) if rec.get("started_at") else None,
                    finished_at=str(rec["finished_at"]) if rec.get("finished_at") else None,
                    updated_at=now,
                )
            )
            upserted += 1
        else:
            changed = (
                cur.total_tokens != total
                or cur.turn_count != turns
                or abs(float(cur.estimated_cost_usd) - cost) > 1e-9
                or cur.role != str(rec.get("role") or "orchestrator")
                or cur.round != int(rec.get("round") or 0)
            )
            if changed:
                cur.runtime = str(rec.get("runtime") or "unknown")
                cur.model = str(rec.get("model") or "unknown")
                cur.provider = str(rec.get("provider") or "")
                cur.role = str(rec.get("role") or "orchestrator")
                cur.round = int(rec.get("round") or 0)
                cur.input_tokens = inp
                cur.cache_write_tokens = cw
                cur.cache_read_tokens = cr
                cur.output_tokens = out
                cur.reasoning_tokens = reasoning
                cur.total_tokens = total
                cur.turn_count = turns
                cur.estimated_cost_usd = cost
                cur.pricing_source = str(rec.get("pricing_source") or "unpriced")
                cur.started_at = str(rec["started_at"]) if rec.get("started_at") else None
                cur.finished_at = str(rec["finished_at"]) if rec.get("finished_at") else None
                cur.updated_at = now
                upserted += 1

    for stale_key, stale_row in existing.items():
        if stale_key not in seen_keys:
            session.delete(stale_row)

    return upserted


def _seed_tracker_link_from_metadata(
    session: Session,
    *,
    project_id: int,
    entity_type: str,
    entity_key: str,
    provider: str,
    external_id: str,
    external_url: str | None,
    parent_external_id: str | None,
    now: str,
) -> None:
    existing = session.execute(
        select(TrackerLink).where(
            TrackerLink.project_id == project_id,
            TrackerLink.entity_type == entity_type,
            TrackerLink.entity_key == entity_key,
            TrackerLink.provider == provider,
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(
            TrackerLink(
                project_id=project_id,
                entity_type=entity_type,
                entity_key=entity_key,
                provider=provider,
                external_id=external_id,
                external_url=external_url,
                parent_external_id=parent_external_id,
                updated_at=now,
            )
        )
    else:
        if not existing.external_id and external_id:
            existing.external_id = external_id
        if external_url and not existing.external_url:
            existing.external_url = external_url
        if parent_external_id and not existing.parent_external_id:
            existing.parent_external_id = parent_external_id


def _ingest_tracker_links_file(session: Session, root: Path, project_id: int, now: str) -> None:
    links_path = root / "factory" / "tracker-links.json"
    if not links_path.exists():
        return
    try:
        raw = json.loads(links_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(raw, dict):
        return
    for entity_type, bucket_key in (("adr", "adrs"), ("job", "jobs")):
        bucket = raw.get(bucket_key)
        if not isinstance(bucket, dict):
            continue
        for entity_key, entry in bucket.items():
            if not isinstance(entry, dict):
                continue
            provider = str(entry.get("provider") or "").strip()
            ext_id = str(entry.get("external_id") or "").strip()
            if not provider or not ext_id:
                continue
            _seed_tracker_link_from_metadata(
                session,
                project_id=project_id,
                entity_type=entity_type,
                entity_key=str(entity_key),
                provider=provider,
                external_id=ext_id,
                external_url=str(entry["url"]) if entry.get("url") else None,
                parent_external_id=str(entry["parent_external_id"]) if entry.get("parent_external_id") else None,
                now=now,
            )


def ingest_project(session: Session, project: Project) -> dict[str, Any]:
    root = Path(project.root_path)
    factory_dir = root / "factory"
    board_path = factory_dir / "board.json"
    events_path = factory_dir / "events.jsonl"
    now = utc_now_iso()

    jobs_upserted = 0
    artifacts_upserted = 0
    if board_path.exists():
        raw_text = board_path.read_text(encoding="utf-8").strip()
        board = json.loads(raw_text) if raw_text else {"jobs": []}
        raw_jobs = board.get("jobs", []) if isinstance(board, dict) else []

        seen_keys: set[str] = set()
        for raw_job in raw_jobs:
            job_key = str(raw_job.get("id") or "").strip()
            if not job_key:
                continue
            seen_keys.add(job_key)
            idea = raw_job.get("idea") if isinstance(raw_job.get("idea"), dict) else None
            verify = raw_job.get("verify") if isinstance(raw_job.get("verify"), dict) else None
            active_s, wait_s = _compute_durations(raw_job)

            job_row = session.execute(
                select(Job).where(Job.project_id == project.id, Job.job_key == job_key)
            ).scalar_one_or_none()

            if job_row is None:
                job_row = Job(project_id=project.id, job_key=job_key, title=str(raw_job.get("title") or job_key))
                session.add(job_row)

            job_row.title = str(raw_job.get("title") or job_key)
            job_row.branch = str(raw_job.get("branch") or "")
            job_row.worktree = str(raw_job.get("worktree") or "")
            job_row.stage = str(raw_job.get("stage") or "spec")
            job_row.round = int(raw_job.get("round") or 0)
            job_row.ui = bool(raw_job.get("ui", False))
            job_row.decision = raw_job.get("decision")
            job_row.draft_pr = bool(raw_job.get("draft_pr", False))
            job_row.pr_url = raw_job.get("pr")
            job_row.note = str(raw_job.get("note") or "")
            job_row.idea_slug = str(idea["slug"]) if idea and idea.get("slug") else None
            job_row.idea_n = int(idea["n"]) if idea and idea.get("n") is not None else None
            job_row.idea_m = int(idea["m"]) if idea and idea.get("m") is not None else None
            job_row.current_round_head_sha = raw_job.get("current_round_head_sha")
            job_row.verify_status = str(verify.get("status")) if verify and verify.get("status") else None
            job_row.verify_duration_s = (
                int(verify["duration_seconds"]) if verify and verify.get("duration_seconds") is not None else None
            )
            job_row.verify_json = json.dumps(verify) if verify is not None else None
            job_row.active_seconds = active_s
            job_row.wait_seconds = wait_s
            job_row.stage_durations_json = json.dumps(raw_job.get("stage_durations") or {})
            job_row.skipped_gates_json = json.dumps(raw_job.get("skipped_gates") or [])
            job_row.reviews_json = json.dumps(raw_job.get("reviews") or {})
            job_row.history_json = json.dumps(raw_job.get("history") or [])
            runtime_obj = raw_job.get("runtime") if isinstance(raw_job.get("runtime"), dict) else None
            job_row.runtime_json = json.dumps(runtime_obj) if runtime_obj is not None else None
            tracker_obj = raw_job.get("tracker") if isinstance(raw_job.get("tracker"), dict) else None
            job_row.tracker_json = json.dumps(tracker_obj) if tracker_obj is not None else None
            job_row.started_at = raw_job.get("started_at")
            job_row.stage_entered_at = raw_job.get("stage_entered_at")
            job_row.updated_at = raw_job.get("updated") or now
            session.flush()

            # Rebuild review rows from history + current round
            session.execute(delete(JobReview).where(JobReview.job_id == job_row.id))
            recorded_rounds: set[tuple[int, str]] = set()
            for hist in raw_job.get("history") or []:
                if not isinstance(hist, dict):
                    continue
                rnd = int(hist.get("round") or 0)
                sha = hist.get("head_sha")
                for rev_name, verdict in (hist.get("reviews") or {}).items():
                    key = (rnd, str(rev_name))
                    recorded_rounds.add(key)
                    session.add(
                        JobReview(
                            job_id=job_row.id,
                            round=rnd,
                            reviewer=str(rev_name),
                            verdict=str(verdict),
                            head_sha=str(sha) if sha else None,
                            report_path=f"round-{rnd}/review-{rev_name}.md",
                        )
                    )
            cur_rnd = int(raw_job.get("round") or 0)
            if cur_rnd > 0:
                for rev_name, verdict in (raw_job.get("reviews") or {}).items():
                    key = (cur_rnd, str(rev_name))
                    if key in recorded_rounds:
                        continue
                    session.add(
                        JobReview(
                            job_id=job_row.id,
                            round=cur_rnd,
                            reviewer=str(rev_name),
                            verdict=str(verdict),
                            head_sha=raw_job.get("current_round_head_sha"),
                            report_path=f"round-{cur_rnd}/review-{rev_name}.md",
                        )
                    )

            # Rebuild check rows
            session.execute(delete(JobCheck).where(JobCheck.job_id == job_row.id))
            for chk in raw_job.get("checks") or []:
                if not isinstance(chk, dict):
                    continue
                session.add(
                    JobCheck(
                        job_id=job_row.id,
                        ac=str(chk.get("ac") or ""),
                        text=str(chk.get("text") or ""),
                        how=str(chk.get("how") or ""),
                        status=str(chk.get("status") or "open"),
                        verified_date=chk.get("date"),
                        note=chk.get("note"),
                    )
                )
            artifacts_upserted += _ingest_job_artifacts(session, root, job_row, now)
            _ingest_job_usage(session, root, job_row, now)
            if tracker_obj and tracker_obj.get("provider") and tracker_obj.get("external_id"):
                _seed_tracker_link_from_metadata(
                    session,
                    project_id=project.id,
                    entity_type="job",
                    entity_key=job_key,
                    provider=str(tracker_obj["provider"]),
                    external_id=str(tracker_obj["external_id"]),
                    external_url=str(tracker_obj["url"]) if tracker_obj.get("url") else None,
                    parent_external_id=(
                        str(tracker_obj["parent_external_id"])
                        if tracker_obj.get("parent_external_id")
                        else None
                    ),
                    now=now,
                )
            jobs_upserted += 1

    _ingest_tracker_links_file(session, root, project.id, now)

    events_inserted = 0
    if events_path.exists():
        existing_hashes = set(
            session.execute(select(Event.event_hash).where(Event.project_id == project.id)).scalars().all()
        )
        for idx, raw_line in enumerate(events_path.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = str(ev.get("ts") or "")
            job_key = str(ev.get("job_id") or "")
            event_name = str(ev.get("event") or "")
            runtime = str(ev.get("agent_runtime") or "claude-code")
            data_str = json.dumps(ev.get("data") or {}, sort_keys=True)
            digest = hashlib.sha256(
                f"{project.slug}|{idx}|{ts}|{job_key}|{event_name}|{data_str}".encode()
            ).hexdigest()
            if digest in existing_hashes:
                continue
            existing_hashes.add(digest)
            session.add(
                Event(
                    project_id=project.id,
                    job_key=job_key,
                    ts=ts,
                    event=event_name,
                    agent_runtime=runtime,
                    data_json=data_str,
                    event_hash=digest,
                )
            )
            events_inserted += 1

    project.last_synced_at = now
    project.updated_at = now
    session.flush()
    return {
        "project": project.slug,
        "jobs_upserted": jobs_upserted,
        "artifacts_upserted": artifacts_upserted,
        "events_inserted": events_inserted,
    }


def ingest_all(session: Session) -> list[dict[str, Any]]:
    projects = sync_projects_from_config(session)
    return [ingest_project(session, p) for p in projects]


def mutate_repo_check(
    session: Session,
    project: Project,
    job_key: str,
    ac: str,
    status: str,
    note: str | None = None,
) -> dict[str, Any]:
    if status not in ("open", "verified", "failed"):
        raise ValueError(f"Invalid check status '{status}'")
    store = RepoBoardStore(Path(project.root_path), project_slug=project.slug)
    today = utc_today_str()
    ac_target = ac.strip()
    found = [False]

    def mut(job: dict[str, Any]) -> dict[str, Any]:
        for c in job.get("checks", []):
            if str(c.get("ac", "")).lower() == ac_target.lower():
                c["status"] = status
                c["date"] = today
                if note is not None:
                    c["note"] = note
                found[0] = True
                break
        if not found[0]:
            raise KeyError(f"Check '{ac_target}' not found on job '{job_key}'")
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_key, mut)
    checks_md = store.factory_dir / "jobs" / job_key / "checks.md"
    checks_md.parent.mkdir(parents=True, exist_ok=True)
    note_suffix = f": {note}" if note else ""
    with checks_md.open("a", encoding="utf-8") as fh:
        fh.write(f"{today} {ac_target} {status}{note_suffix}\n")
    store.emit_event(job_key, "check.updated", {"ac": ac_target, "status": status, "note": note or ""})
    ingest_project(session, project)
    open_remaining = sum(1 for c in updated.get("checks", []) if c.get("status") in ("open", "failed"))
    return {"job_id": job_key, "ac": ac_target, "status": status, "open_remaining": open_remaining}


def verify_all_repo_checks(
    session: Session,
    project: Project,
    job_key: str,
    note: str | None = None,
) -> dict[str, Any]:
    store = RepoBoardStore(Path(project.root_path), project_slug=project.slug)
    today = utc_today_str()
    count = [0]

    def mut(job: dict[str, Any]) -> dict[str, Any]:
        for c in job.get("checks", []):
            if c.get("status") == "open":
                c["status"] = "verified"
                c["date"] = today
                if note is not None:
                    c["note"] = note
                count[0] += 1
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_key, mut)
    if count[0] > 0:
        checks_md = store.factory_dir / "jobs" / job_key / "checks.md"
        checks_md.parent.mkdir(parents=True, exist_ok=True)
        note_suffix = f": {note}" if note else ""
        with checks_md.open("a", encoding="utf-8") as fh:
            fh.write(f"{today} ALL ({count[0]} checks) verified{note_suffix}\n")
        store.emit_event(job_key, "check.updated", {"ac": "ALL", "status": "verified", "count": count[0], "note": note or ""})
    ingest_project(session, project)
    open_remaining = sum(1 for c in updated.get("checks", []) if c.get("status") in ("open", "failed"))
    return {"job_id": job_key, "verified_count": count[0], "open_remaining": open_remaining}


def update_repo_job_runtime(
    session: Session,
    project: Project,
    job_key: str,
    runtime: dict[str, Any] | None,
) -> dict[str, Any]:
    store = RepoBoardStore(Path(project.root_path), project_slug=project.slug)

    def mut(job: dict[str, Any]) -> dict[str, Any]:
        job["runtime"] = runtime
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_key, mut)
    store.emit_event(
        job_key,
        "agent.bound" if runtime else "agent.unbound",
        {"pane_id": (runtime or {}).get("pane_id"), "workspace_id": (runtime or {}).get("workspace_id")},
        runtime="dashboard",
    )
    ingest_project(session, project)
    return {"job_id": job_key, "runtime": updated.get("runtime")}


def record_repo_agent_event(
    session: Session,
    project: Project,
    job_key: str,
    event_name: str,
    data: dict[str, Any],
) -> None:
    store = RepoBoardStore(Path(project.root_path), project_slug=project.slug)
    store.emit_event(job_key, event_name, data, runtime="dashboard")
    ingest_project(session, project)
