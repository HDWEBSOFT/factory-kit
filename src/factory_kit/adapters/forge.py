"""Forge adapters (GitHub gh CLI, Azure DevOps az CLI) for PR sync."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from factory_kit.adapters.verify import terminate_stale_verify
from factory_kit.config import load_repo_policy, utc_now_iso
from factory_kit.db.models import Project
from factory_kit.ingest import RepoBoardStore, ingest_project, set_stage
from factory_kit.tracker_sync import maybe_auto_sync_job


def _extract_pr_id(pr_url_or_id: str) -> str | None:
    m = re.search(r"(\d+)/?$", pr_url_or_id.strip())
    return m.group(1) if m else None


def apply_pr_sync_state(
    store: RepoBoardStore,
    job: dict[str, Any],
    status: str,
    pr_id: str | int | None,
    dry_run: bool = False,
    pr_url: str | None = None,
) -> dict[str, Any]:
    job_id = str(job["id"])
    st_lower = status.strip().lower()
    pr_label = f"#{pr_id}" if pr_id else ""
    prev_stage = str(job.get("stage") or "pr-open")

    if st_lower in ("completed", "merged"):
        open_checks = sum(1 for c in job.get("checks", []) if c.get("status") in ("open", "failed"))
        wt_rel = str(job.get("worktree") or f".worktrees/{job_id}")
        wt_path = Path(wt_rel)
        if not wt_path.is_absolute():
            wt_path = store.root / wt_path
        worktree_removed = False
        warnings: list[str] = []
        completed_note = f"PR {pr_label} completed" if pr_label else "PR completed"

        if not dry_run:
            terminate_stale_verify(store.factory_dir / "jobs" / job_id)
            if wt_path.exists():
                rm_proc = subprocess.run(
                    ["git", "-C", str(store.root), "worktree", "remove", str(wt_path)],
                    capture_output=True,
                    text=True,
                )
                if rm_proc.returncode == 0:
                    worktree_removed = True
                else:
                    warnings.append(f"worktree remove failed: {(rm_proc.stderr or rm_proc.stdout).strip()}")

            now_iso = utc_now_iso()

            def mutate(j: dict[str, Any]) -> dict[str, Any]:
                set_stage(j, "merged", now_iso)
                j["draft_pr"] = False
                if pr_url:
                    j["pr"] = pr_url
                j["note"] = completed_note
                j["updated"] = now_iso
                return j

            store.update_job(job_id, mutate)
            store.emit_event(
                job_id,
                "stage.changed",
                {"from": prev_stage, "to": "merged", "round": job.get("round"), "skip_gate": None},
            )

        return {
            "job_id": job_id,
            "status": "completed",
            "new_stage": "merged",
            "pr_id": str(pr_id) if pr_id is not None else None,
            "worktree_removed": worktree_removed,
            "open_checks": open_checks,
            "warnings": warnings,
        }

    if st_lower in ("abandoned", "closed"):
        abandoned_note = f"PR {pr_label} was abandoned" if pr_label else "PR was abandoned"
        if not dry_run:
            terminate_stale_verify(store.factory_dir / "jobs" / job_id)
            now_iso = utc_now_iso()

            def mutate(j: dict[str, Any]) -> dict[str, Any]:
                set_stage(j, "needs-human", now_iso)
                j["note"] = abandoned_note
                j["updated"] = now_iso
                return j

            store.update_job(job_id, mutate)
            store.emit_event(
                job_id,
                "stage.changed",
                {"from": prev_stage, "to": "needs-human", "round": job.get("round"), "skip_gate": None},
            )

        return {
            "job_id": job_id,
            "status": "abandoned",
            "new_stage": "needs-human",
            "pr_id": str(pr_id) if pr_id is not None else None,
            "worktree_removed": False,
            "open_checks": 0,
            "warnings": [],
        }

    return {
        "job_id": job_id,
        "status": st_lower or "active",
        "new_stage": "pr-open",
        "pr_id": str(pr_id) if pr_id is not None else None,
        "worktree_removed": False,
        "open_checks": 0,
        "warnings": [],
    }


def sync_project(
    session: Session,
    project: Project,
    dry_run: bool = False,
    mark_merged: str | None = None,
    pr_url: str | None = None,
) -> dict[str, Any]:
    root = Path(project.root_path)
    policy = load_repo_policy(root, stack_hint=project.stack)
    base_branch = project.base_branch or policy.get("base_branch", "origin/dev")
    remote = base_branch.split("/", 1)[0] if "/" in base_branch else "origin"
    branch = base_branch.split("/", 1)[1] if "/" in base_branch else base_branch
    store = RepoBoardStore(root, project_slug=project.slug)
    forge = project.forge or policy.get("forge", "manual")

    if mark_merged:
        job = store.get_job(mark_merged)
        eff_pr_url = pr_url or job.get("pr")
        pr_id = _extract_pr_id(str(eff_pr_url or ""))
        if not dry_run:
            subprocess.run(["git", "-C", str(root), "fetch", remote, branch], capture_output=True, text=True)
        res = apply_pr_sync_state(store, job, "completed", pr_id, dry_run=dry_run, pr_url=pr_url)
        if not dry_run:
            ingest_project(session, project)
            maybe_auto_sync_job(root, str(job["id"]), "merged")
        prompts = [res] if res["open_checks"] > 0 else []
        return {
            "project": project.slug,
            "forge": forge,
            "checked": 1,
            "synced": [res],
            "open_checks_prompts": prompts,
            "errors": [],
            "dry_run": dry_run,
        }

    pr_open_jobs = [j for j in store.list_jobs() if j.get("stage") == "pr-open" and j.get("pr")]
    synced: list[dict[str, Any]] = []
    open_checks_prompts: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    fetched = False

    if forge == "manual":
        return {
            "project": project.slug,
            "forge": forge,
            "checked": len(pr_open_jobs),
            "synced": [],
            "open_checks_prompts": [],
            "errors": [],
            "dry_run": dry_run,
        }

    for job in pr_open_jobs:
        job_pr = str(job["pr"])
        pr_id = _extract_pr_id(job_pr)

        if forge == "github":
            proc = subprocess.run(
                ["gh", "pr", "view", job_pr, "--json", "state,number"],
                cwd=str(root),
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                errors.append({"job_id": str(job["id"]), "pr": job_pr, "error": (proc.stderr or proc.stdout).strip()})
                continue
            data = json.loads(proc.stdout)
            status = str(data.get("state") or "OPEN").lower()
            pr_id = str(data.get("number") or pr_id or "")
        elif forge == "azure":
            if not pr_id:
                errors.append({"job_id": str(job["id"]), "pr": job_pr, "error": "Could not extract numeric PR id"})
                continue
            proc = subprocess.run(
                ["az", "repos", "pr", "show", "--id", pr_id, "--query", "{status:status}", "--output", "json"],
                cwd=str(root),
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                errors.append({"job_id": str(job["id"]), "pr": job_pr, "error": (proc.stderr or proc.stdout).strip()})
                continue
            data = json.loads(proc.stdout)
            status = str(data.get("status") or "active").lower()
        else:
            continue

        if status in ("completed", "merged") and not dry_run and not fetched:
            subprocess.run(["git", "-C", str(root), "fetch", remote, branch], capture_output=True, text=True)
            fetched = True

        result = apply_pr_sync_state(store, job, status, pr_id, dry_run=dry_run)
        synced.append(result)
        if status in ("completed", "merged") and result["open_checks"] > 0:
            open_checks_prompts.append(
                {"job_id": result["job_id"], "pr_id": pr_id, "open_checks": result["open_checks"]}
            )

    if not dry_run and synced:
        ingest_project(session, project)
        for item in synced:
            new_stage = str(item.get("new_stage") or "")
            if new_stage in ("merged", "needs-human"):
                maybe_auto_sync_job(root, str(item["job_id"]), new_stage)

    return {
        "project": project.slug,
        "forge": forge,
        "checked": len(pr_open_jobs),
        "synced": synced,
        "open_checks_prompts": open_checks_prompts,
        "errors": errors,
        "dry_run": dry_run,
    }
