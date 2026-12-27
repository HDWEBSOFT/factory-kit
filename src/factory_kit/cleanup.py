"""Safe local and remote worktree cleanup for completed/merged factory jobs."""

from __future__ import annotations

import json
import posixpath
import shlex
import subprocess
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import HerdrError, exec_remote
from factory_kit.config import load_global_config, load_remote_config
from factory_kit.dispatch.slots import get_dispatch_queue_state
from factory_kit.remote.machines import check_remote_machine


def _git(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _is_dirty_worktree(wt: Path) -> bool:
    proc = _git(wt, ["status", "--porcelain"])
    if proc.returncode != 0:
        return True
    return bool((proc.stdout or "").strip())


def _load_board_jobs(root: Path) -> list[dict[str, Any]]:
    board_path = root / "factory" / "board.json"
    if not board_path.exists():
        return []
    try:
        data = json.loads(board_path.read_text(encoding="utf-8"))
        return [j for j in (data.get("jobs") or []) if isinstance(j, dict) and j.get("id")]
    except (OSError, json.JSONDecodeError):
        return []


def _cleanup_remote_dispatch_worktrees(
    root: Path,
    *,
    jobs_by_id: dict[str, dict[str, Any]],
    eligible_stages: set[str],
    dry_run: bool,
) -> list[dict[str, Any]]:
    remote_cfg = load_remote_config(root)
    machines = remote_cfg.get("machines") or {}
    reports: list[dict[str, Any]] = []

    for machine_id, m_entry in sorted(machines.items()):
        remote_root = str((m_entry or {}).get("root_path") or "").strip()
        if not remote_root:
            continue
        m_report: dict[str, Any] = {
            "machine": machine_id,
            "remote_root": remote_root,
            "online": False,
            "removed": [],
            "skipped": [],
            "errors": [],
        }
        try:
            status = check_remote_machine(root, machine_id)
        except ValueError as exc:
            m_report["errors"].append(str(exc))
            reports.append(m_report)
            continue
        if not status.get("online"):
            m_report["errors"].append(status.get("error") or f"Machine '{machine_id}' is offline")
            reports.append(m_report)
            continue

        m_report["online"] = True
        hc_machine = status["hc_machine"]
        # Never remove a remote dispatch worktree currently held by an active worker
        q_state = get_dispatch_queue_state(machine=machine_id)
        active_job_ids = {
            str(item.get("job_id") or "")
            for item in (q_state.get("active") or []) + (q_state.get("queued") or [])
            if isinstance(item, dict)
        }

        wt_parent = posixpath.join(remote_root, ".worktrees")
        try:
            ls_res = exec_remote(
                hc_machine,
                [
                    "sh",
                    "-c",
                    f"if [ -d {shlex.quote(wt_parent)} ]; then ls -1 {shlex.quote(wt_parent)}; fi",
                ],
                timeout=20.0,
            )
        except HerdrError as exc:
            m_report["errors"].append(str(exc))
            reports.append(m_report)
            continue

        if not ls_res.get("ok"):
            m_report["errors"].append(str(ls_res.get("stderr") or "Failed to list remote .worktrees").strip())
            reports.append(m_report)
            continue

        removed_any = False
        for name in sorted(ln.strip() for ln in (ls_res.get("stdout") or "").splitlines() if ln.strip()):
            # Strictly only touch fk-dispatch-<job_id>; never touch warm _verify-runner* caches.
            if not name.startswith("fk-dispatch-"):
                continue
            job_id = name[len("fk-dispatch-") :]
            remote_wt = posixpath.join(wt_parent, name)
            if job_id in active_job_ids:
                m_report["skipped"].append({"job_id": job_id, "path": remote_wt, "reason": "active_dispatch"})
                continue
            job = jobs_by_id.get(job_id)
            stage = str(job.get("stage") or "") if job else "orphaned"
            if job is not None and stage not in eligible_stages:
                m_report["skipped"].append({"job_id": job_id, "path": remote_wt, "reason": f"stage:{stage}"})
                continue

            if dry_run:
                m_report["removed"].append({"job_id": job_id, "path": remote_wt, "stage": stage, "dry_run": True})
                continue

            rm_script = (
                f"git -C {shlex.quote(remote_root)} worktree remove --force {shlex.quote(remote_wt)} 2>/dev/null "
                f"|| rm -rf {shlex.quote(remote_wt)}"
            )
            try:
                rm_res = exec_remote(hc_machine, ["sh", "-c", rm_script], timeout=45.0)
            except HerdrError as exc:
                m_report["errors"].append(f"{job_id}: {exc}")
                continue
            if rm_res.get("ok"):
                removed_any = True
                m_report["removed"].append({"job_id": job_id, "path": remote_wt, "stage": stage})
            else:
                m_report["errors"].append(
                    f"{job_id}: {str(rm_res.get('stderr') or rm_res.get('stdout') or 'remove failed').strip()}"
                )

        if removed_any and not dry_run:
            try:
                exec_remote(hc_machine, ["git", "-C", remote_root, "worktree", "prune"], timeout=20.0)
            except HerdrError:
                pass
        reports.append(m_report)

    return reports


def cleanup_repo_worktrees(
    root: Path,
    *,
    include_failed: bool = False,
    include_remote: bool = False,
    delete_branches: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely prune local (and optionally remote) worktrees for merged/completed jobs."""
    resolved_root = root.expanduser().resolve()
    jobs = _load_board_jobs(resolved_root)
    jobs_by_id = {str(j["id"]): j for j in jobs}
    eligible_stages = {"merged", "failed"} if include_failed else {"merged"}

    local_removed: list[dict[str, Any]] = []
    local_skipped: list[dict[str, Any]] = []
    branches_deleted: list[str] = []
    branches_skipped: list[dict[str, str]] = []
    errors: list[str] = []

    for job in jobs:
        job_id = str(job["id"])
        stage = str(job.get("stage") or "")
        if stage not in eligible_stages:
            continue

        wt_rel = str(job.get("worktree") or f".worktrees/{job_id}")
        wt_path = Path(wt_rel) if Path(wt_rel).is_absolute() else (resolved_root / wt_rel)
        if wt_path.exists():
            if _is_dirty_worktree(wt_path):
                local_skipped.append({"job_id": job_id, "path": str(wt_path), "reason": "dirty_worktree"})
                continue
            if dry_run:
                local_removed.append({"job_id": job_id, "path": str(wt_path), "stage": stage, "dry_run": True})
            else:
                proc = _git(resolved_root, ["worktree", "remove", str(wt_path)])
                if proc.returncode == 0:
                    local_removed.append({"job_id": job_id, "path": str(wt_path), "stage": stage})
                else:
                    errors.append(
                        f"worktree remove {job_id}: {(proc.stderr or proc.stdout or '').strip()}"
                    )
                    continue

        if delete_branches:
            branch = str(job.get("branch") or f"factory/{job_id}").strip()
            if branch and branch not in ("main", "master", "dev"):
                exists = _git(resolved_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
                if exists.returncode == 0:
                    if dry_run:
                        branches_deleted.append(branch)
                    else:
                        del_proc = _git(resolved_root, ["branch", "-d", branch])
                        if del_proc.returncode == 0:
                            branches_deleted.append(branch)
                        else:
                            branches_skipped.append(
                                {
                                    "branch": branch,
                                    "reason": (del_proc.stderr or del_proc.stdout or "not merged").strip(),
                                }
                            )

    if local_removed and not dry_run:
        _git(resolved_root, ["worktree", "prune"])

    remote_reports = (
        _cleanup_remote_dispatch_worktrees(
            resolved_root,
            jobs_by_id=jobs_by_id,
            eligible_stages=eligible_stages,
            dry_run=dry_run,
        )
        if include_remote
        else []
    )

    return {
        "root": str(resolved_root),
        "dry_run": dry_run,
        "include_failed": include_failed,
        "local_removed": local_removed,
        "local_skipped": local_skipped,
        "branches_deleted": branches_deleted,
        "branches_skipped": branches_skipped,
        "remote": remote_reports,
        "errors": errors,
    }


def cleanup_all_projects(
    *,
    include_failed: bool = False,
    include_remote: bool = False,
    delete_branches: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run safe worktree cleanup across every registered project in `~/.factory-kit/config.toml`."""
    cfg = load_global_config()
    results: list[dict[str, Any]] = []
    for proj in cfg.get("projects") or []:
        if not isinstance(proj, dict) or not proj.get("root_path"):
            continue
        root = Path(str(proj["root_path"])).expanduser()
        if not root.exists():
            continue
        res = cleanup_repo_worktrees(
            root,
            include_failed=include_failed,
            include_remote=include_remote,
            delete_branches=delete_branches,
            dry_run=dry_run,
        )
        res["project"] = str(proj.get("slug") or root.name)
        results.append(res)
    return {
        "dry_run": dry_run,
        "projects": results,
        "total_local_removed": sum(len(r["local_removed"]) for r in results),
        "total_remote_removed": sum(
            sum(len(m["removed"]) for m in r["remote"]) for r in results
        ),
        "total_branches_deleted": sum(len(r["branches_deleted"]) for r in results),
    }
