"""Tracker link persistence (tracker-links.json, board.json, DB rows) and mode/status helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from factory_kit.adapters.tracker.base import TrackerError
from factory_kit.config import load_repo_config, load_tracker_config, resolve_tracker_token, utc_now_iso
from factory_kit.db.models import Project, TrackerLink
from factory_kit.ingest import RepoBoardStore, atomic_write_text, ingest_project


def _load_repo_links_file(root: Path) -> dict[str, Any]:
    path = root / "factory" / "tracker-links.json"
    if not path.exists():
        return {"adrs": {}, "jobs": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("adrs", {})
            data.setdefault("jobs", {})
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"adrs": {}, "jobs": {}}


def _save_repo_link(
    root: Path,
    *,
    entity_type: str,
    entity_key: str,
    provider: str,
    external_id: str,
    url: str | None,
    parent_external_id: str | None,
    synced_at: str | None,
) -> None:
    data = _load_repo_links_file(root)
    bucket_key = "adrs" if entity_type == "adr" else "jobs"
    bucket = data.setdefault(bucket_key, {})
    bucket[entity_key] = {
        "provider": provider,
        "external_id": external_id,
        "url": url,
        "parent_external_id": parent_external_id,
        "last_synced_at": synced_at,
    }
    atomic_write_text(root / "factory" / "tracker-links.json", json.dumps(data, indent=2, sort_keys=True) + "\n")


def _write_job_tracker_to_board(
    store: RepoBoardStore,
    job_key: str,
    *,
    provider: str,
    external_id: str,
    url: str | None,
    parent_external_id: str | None,
    synced_at: str | None,
) -> None:
    tracker_meta = {
        "provider": provider,
        "external_id": external_id,
        "url": url,
        "parent_external_id": parent_external_id,
        "last_synced_at": synced_at,
    }

    def mut(job: dict[str, Any]) -> dict[str, Any]:
        job["tracker"] = tracker_meta
        return job

    store.update_job(job_key, mut)


def _get_or_init_link(
    session: Session,
    *,
    project_id: int,
    entity_type: str,
    entity_key: str,
    provider: str,
) -> TrackerLink | None:
    return session.execute(
        select(TrackerLink).where(
            TrackerLink.project_id == project_id,
            TrackerLink.entity_type == entity_type,
            TrackerLink.entity_key == entity_key,
            TrackerLink.provider == provider,
        )
    ).scalar_one_or_none()


def _upsert_link_row(
    session: Session,
    *,
    project_id: int,
    entity_type: str,
    entity_key: str,
    provider: str,
    external_id: str,
    external_url: str | None,
    parent_external_id: str | None,
    last_synced_sha: str | None,
    last_synced_at: str | None,
    last_error: str | None,
    now: str,
) -> TrackerLink:
    row = _get_or_init_link(
        session,
        project_id=project_id,
        entity_type=entity_type,
        entity_key=entity_key,
        provider=provider,
    )
    if row is None:
        row = TrackerLink(
            project_id=project_id,
            entity_type=entity_type,
            entity_key=entity_key,
            provider=provider,
            external_id=external_id,
            external_url=external_url,
            parent_external_id=parent_external_id,
            last_synced_sha=last_synced_sha,
            last_synced_at=last_synced_at,
            last_error=last_error,
            updated_at=now,
        )
        session.add(row)
    else:
        row.external_id = external_id
        if external_url is not None:
            row.external_url = external_url
        row.parent_external_id = parent_external_id
        if last_synced_sha is not None:
            row.last_synced_sha = last_synced_sha
        if last_synced_at is not None:
            row.last_synced_at = last_synced_at
        row.last_error = last_error
        row.updated_at = now
    session.flush()
    return row


def get_project_tracker_status(session: Session, project: Project) -> dict[str, Any]:
    """Return non-secret tracker configuration summary and link stats for a project."""
    root = Path(project.root_path)
    cfg = load_tracker_config(root)
    token_configured = bool(resolve_tracker_token(cfg, project.slug, repo_root=root))
    links = session.execute(select(TrackerLink).where(TrackerLink.project_id == project.id)).scalars().all()
    return {
        "project": project.slug,
        "provider": cfg["provider"],
        "enabled": bool(cfg.get("enabled", False)),
        "workspace_id": str(cfg.get("workspace_id") or ""),
        "list_id": str(cfg.get("board_id") or cfg.get("list_id") or ""),
        "board_id": str(cfg.get("board_id") or cfg.get("list_id") or ""),
        "sync_mode": str(cfg.get("sync_mode") or "auto"),
        "sync_on": list(cfg.get("sync_on") or []),
        "collapse_single_slice": bool(cfg.get("collapse_single_slice", True)),
        "token_configured": token_configured,
        "token_env": str(cfg.get("token_env") or ""),
        "token_file": str(cfg.get("token_file") or ""),
        "linked_adrs": sum(1 for lnk in links if lnk.entity_type == "adr"),
        "linked_jobs": sum(1 for lnk in links if lnk.entity_type == "job"),
        "error_count": sum(1 for lnk in links if lnk.last_error),
    }


def link_entity_to_tracker(
    session: Session,
    project: Project,
    *,
    entity_type: str,
    entity_key: str,
    external_id: str,
    external_url: str | None = None,
    parent_external_id: str | None = None,
) -> dict[str, Any]:
    if entity_type not in ("job", "adr"):
        raise ValueError(f"Unsupported entity_type '{entity_type}'")
    clean_ext_id = external_id.strip()
    if not clean_ext_id:
        raise ValueError("external_id is required")

    root = Path(project.root_path)
    cfg = load_tracker_config(root)
    provider = str(cfg.get("provider") or "none")
    if provider == "none":
        provider = "clickup"

    url = (external_url or "").strip() or (
        f"https://app.clickup.com/t/{clean_ext_id}" if provider == "clickup" else None
    )
    now = utc_now_iso()
    store = RepoBoardStore(root, project_slug=project.slug)
    if entity_type == "job":
        store.get_job(entity_key)
        _write_job_tracker_to_board(
            store,
            entity_key,
            provider=provider,
            external_id=clean_ext_id,
            url=url,
            parent_external_id=parent_external_id,
            synced_at=None,
        )
        store.emit_event(
            entity_key,
            "tracker.linked",
            {"provider": provider, "external_id": clean_ext_id, "url": url},
            runtime="tracker",
        )

    _save_repo_link(
        root,
        entity_type=entity_type,
        entity_key=entity_key,
        provider=provider,
        external_id=clean_ext_id,
        url=url,
        parent_external_id=parent_external_id,
        synced_at=None,
    )
    _upsert_link_row(
        session,
        project_id=project.id,
        entity_type=entity_type,
        entity_key=entity_key,
        provider=provider,
        external_id=clean_ext_id,
        external_url=url,
        parent_external_id=parent_external_id,
        last_synced_sha=None,
        last_synced_at=None,
        last_error=None,
        now=now,
    )
    ingest_project(session, project)
    return {
        "project": project.slug,
        "entity_type": entity_type,
        "entity_key": entity_key,
        "provider": provider,
        "external_id": clean_ext_id,
        "url": url,
    }


def set_project_tracker_mode(session: Session, project: Project, sync_mode: str) -> dict[str, Any]:
    """Toggle tracker.sync_mode ('auto' | 'manual') in the project's factory/config.json."""
    clean_mode = sync_mode.strip().lower()
    if clean_mode not in ("auto", "manual"):
        raise ValueError("sync_mode must be 'auto' or 'manual'")
    root = Path(project.root_path)
    cfg_path = root / "factory" / "config.json"
    repo_cfg = load_repo_config(root)
    tracker_section = repo_cfg.get("tracker")
    if not isinstance(tracker_section, dict) or str(tracker_section.get("provider") or "none") == "none":
        raise TrackerError(
            f"Project '{project.slug}' has no tracker configured in factory/config.json",
            status_code=400,
            code="tracker_not_configured",
        )
    tracker_section["sync_mode"] = clean_mode
    repo_cfg["tracker"] = tracker_section
    atomic_write_text(cfg_path, json.dumps(repo_cfg, indent=2) + "\n")
    return get_project_tracker_status(session, project)
