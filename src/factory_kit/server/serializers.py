"""Job, tracker link, and artifact serialization helpers for the dashboard API."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from factory_kit.db.models import Job, JobCheck, JobTokenUsage, Project, TrackerLink
from factory_kit.token_usage.queries import summarize_job_usage_compact


def _serialize_tracker_link(
    link: TrackerLink | None,
    raw_tracker_json: str | None,
    parent_link: TrackerLink | None = None,
) -> dict[str, Any] | None:
    if link is not None:
        return {
            "provider": link.provider,
            "external_id": link.external_id,
            "url": link.external_url,
            "parent_external_id": link.parent_external_id,
            "parent_url": parent_link.external_url if parent_link is not None else None,
            "last_synced_at": link.last_synced_at,
            "last_error": link.last_error,
        }
    if raw_tracker_json:
        try:
            parsed = json.loads(raw_tracker_json)
            if isinstance(parsed, dict) and parsed.get("external_id"):
                return {
                    "provider": parsed.get("provider"),
                    "external_id": parsed.get("external_id"),
                    "url": parsed.get("url"),
                    "parent_external_id": parsed.get("parent_external_id"),
                    "parent_url": parent_link.external_url if parent_link is not None else None,
                    "last_synced_at": parsed.get("last_synced_at"),
                    "last_error": None,
                }
        except json.JSONDecodeError:
            pass
    return None


def _serialize_job(
    job: Job,
    project: Project,
    checks: list[JobCheck] | None = None,
    tracker_link: TrackerLink | None = None,
    parent_tracker_link: TrackerLink | None = None,
    usage_rows: list[JobTokenUsage] | None = None,
) -> dict[str, Any]:
    job_checks = checks if checks is not None else list(job.checks)
    open_checks = sum(1 for c in job_checks if c.status in ("open", "failed"))
    usage_compact = summarize_job_usage_compact(usage_rows) if usage_rows else None
    return {
        "project": project.slug,
        "project_name": project.name,
        "stack": project.stack,
        "forge": project.forge,
        "id": job.job_key,
        "title": job.title,
        "branch": job.branch,
        "worktree": job.worktree,
        "stage": job.stage,
        "round": job.round,
        "ui": job.ui,
        "decision": job.decision,
        "draft_pr": job.draft_pr,
        "pr": job.pr_url,
        "note": job.note,
        "idea": (
            {"slug": job.idea_slug, "n": job.idea_n, "m": job.idea_m}
            if job.idea_slug
            else None
        ),
        "current_round_head_sha": job.current_round_head_sha,
        "verify": json.loads(job.verify_json) if job.verify_json else None,
        "verify_status": job.verify_status,
        "verify_duration_s": job.verify_duration_s,
        "active_seconds": job.active_seconds,
        "wait_seconds": job.wait_seconds,
        "stage_durations": json.loads(job.stage_durations_json),
        "skipped_gates": json.loads(job.skipped_gates_json),
        "reviews": json.loads(job.reviews_json),
        "history": json.loads(job.history_json),
        "runtime": json.loads(job.runtime_json) if job.runtime_json else None,
        "tracker": _serialize_tracker_link(tracker_link, job.tracker_json, parent_tracker_link),
        "usage": usage_compact,
        "open_checks": open_checks,
        "total_checks": len(job_checks),
        "started_at": job.started_at,
        "stage_entered_at": job.stage_entered_at,
        "updated": job.updated_at,
    }


def _list_job_artifacts(project_root: Path, job_key: str) -> list[str]:
    job_dir = (project_root / "factory" / "jobs" / job_key).resolve()
    if not job_dir.exists() or not job_dir.is_dir():
        return []
    files: list[str] = []
    for p in sorted(job_dir.rglob("*")):
        if not p.is_file():
            continue
        try:
            rel = p.resolve().relative_to(job_dir).as_posix()
        except ValueError:
            continue
        if p.suffix.lower() in (".md", ".log", ".txt", ".json", ".xml"):
            files.append(rel)
    return files


def _validate_artifact_rel_path(rel_path: str) -> str:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise HTTPException(status_code=400, detail="Invalid artifact path")
    parts = [p for p in rel_path.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise HTTPException(status_code=403, detail="Artifact path escapes job directory")
    return "/".join(parts)


def _try_disk_artifact_path(project_root: Path, job_key: str, rel_path: str) -> Path | None:
    clean_rel = _validate_artifact_rel_path(rel_path)
    job_dir = (project_root / "factory" / "jobs" / job_key).resolve()
    candidate = (job_dir / clean_rel).resolve()
    if not candidate.is_relative_to(job_dir):
        raise HTTPException(status_code=403, detail="Artifact path escapes job directory")
    if candidate.exists() and candidate.is_file():
        return candidate
    return None


def _parse_csv_slugs(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]
