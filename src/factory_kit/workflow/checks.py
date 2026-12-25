"""Post-build manual check registration and verification helpers."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlalchemy import select

from factory_kit.config import utc_now_iso, utc_today_str
from factory_kit.db.models import Project
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import mutate_repo_check, sync_projects_from_config, verify_all_repo_checks
from factory_kit.workflow.lifecycle import _load_store, sync_repo_to_db


def open_manual_checks_in_build(build_path: Path) -> list[str]:
    if not build_path.exists():
        return []
    items: list[str] = []
    in_ac = False
    for raw in build_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if re.match(r"^##\s+Acceptance criteria\b", line, re.IGNORECASE):
            in_ac = True
            continue
        if in_ac and re.match(r"^##\s+", line):
            break
        if in_ac and line.startswith("- [ ] "):
            items.append(line[6:].strip())
    return items


def workflow_add_check(root: Path, job_id: str, ac: str, text: str, how: str) -> dict[str, Any]:
    store = _load_store(root)
    today = utc_today_str()
    ac_clean = ac.strip()
    existed = [False]

    def mutate(job: dict[str, Any]) -> dict[str, Any]:
        checks = job.setdefault("checks", [])
        for existing in checks:
            if str(existing.get("ac", "")).lower() == ac_clean.lower():
                existed[0] = True
                existing["text"] = text
                existing["how"] = how
                break
        if not existed[0]:
            checks.append({"ac": ac_clean, "text": text, "how": how, "status": "open"})
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_id, mutate)
    if not existed[0]:
        checks_md = store.factory_dir / "jobs" / job_id / "checks.md"
        checks_md.parent.mkdir(parents=True, exist_ok=True)
        with checks_md.open("a", encoding="utf-8") as fh:
            fh.write(f"{today} {ac_clean} open: {text}\n")
        store.emit_event(job_id, "check.updated", {"ac": ac_clean, "status": "open"})
    sync_repo_to_db(root)
    return {"id": updated["id"], "ac": ac_clean, "total_checks": len(updated["checks"])}


def workflow_update_check(root: Path, job_id: str, ac: str, status: str, note: str | None = None) -> dict[str, Any]:
    store = _load_store(root)
    store.get_job(job_id)
    db_sync_skipped = False
    try:
        engine = create_db_engine()
        init_db(engine)
        with session_scope(engine) as session:
            sync_projects_from_config(session)
            proj = session.execute(select(Project).where(Project.root_path == str(store.root))).scalar_one_or_none()
            if proj is not None:
                return mutate_repo_check(session, proj, job_id, ac, status, note=note)
    except PermissionError:
        db_sync_skipped = True

    # Fallback when repo is not registered in global config.toml or global home is sandbox-blocked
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
            raise KeyError(f"Check '{ac_target}' not found on job '{job_id}'")
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_id, mut)
    checks_md = store.factory_dir / "jobs" / job_id / "checks.md"
    checks_md.parent.mkdir(parents=True, exist_ok=True)
    note_suffix = f": {note}" if note else ""
    with checks_md.open("a", encoding="utf-8") as fh:
        fh.write(f"{today} {ac_target} {status}{note_suffix}\n")
    store.emit_event(job_id, "check.updated", {"ac": ac_target, "status": status, "note": note or ""})
    open_remaining = sum(1 for c in updated.get("checks", []) if c.get("status") in ("open", "failed"))
    out: dict[str, Any] = {"job_id": job_id, "ac": ac_target, "status": status, "open_remaining": open_remaining}
    if db_sync_skipped:
        out["db_sync_skipped"] = True
    return out


def workflow_verify_all(root: Path, job_id: str, note: str | None = None) -> dict[str, Any]:
    store = _load_store(root)
    store.get_job(job_id)
    db_sync_skipped = False
    try:
        engine = create_db_engine()
        init_db(engine)
        with session_scope(engine) as session:
            sync_projects_from_config(session)
            proj = session.execute(select(Project).where(Project.root_path == str(store.root))).scalar_one_or_none()
            if proj is not None:
                return verify_all_repo_checks(session, proj, job_id, note=note)
    except PermissionError:
        db_sync_skipped = True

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

    updated = store.update_job(job_id, mut)
    if count[0] > 0:
        checks_md = store.factory_dir / "jobs" / job_id / "checks.md"
        checks_md.parent.mkdir(parents=True, exist_ok=True)
        note_suffix = f": {note}" if note else ""
        with checks_md.open("a", encoding="utf-8") as fh:
            fh.write(f"{today} ALL ({count[0]} checks) verified{note_suffix}\n")
        store.emit_event(job_id, "check.updated", {"ac": "ALL", "status": "verified", "count": count[0], "note": note or ""})
    open_remaining = sum(1 for c in updated.get("checks", []) if c.get("status") in ("open", "failed"))
    out: dict[str, Any] = {"job_id": job_id, "verified_count": count[0], "open_remaining": open_remaining}
    if db_sync_skipped:
        out["db_sync_skipped"] = True
    return out
