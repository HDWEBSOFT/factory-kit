"""Verification and standalone full-suite (`verify`, `verify-suite`) CLI commands."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import current_herdr_context, notify, report_job_metadata
from factory_kit.adapters.verify import (
    run_dotnet_verify,
    run_generic_verify,
    run_node_ts_verify,
    run_python_ts_verify,
)
from factory_kit.cli.common import _resolve_repo_for_cli
from factory_kit.config import (
    get_herdr_config,
    load_remote_config,
    load_repo_policy,
    resolve_project_slug,
    utc_now_iso,
)
from factory_kit.ingest import RepoBoardStore, atomic_write_text
from factory_kit.remote import RemoteExecutionError, check_remote_machine, run_remote_verify
from factory_kit.verify_queue import acquire_verify_slot
from factory_kit.workflow import git_diff_files, sync_repo_to_db


def _resolve_verify_scope_arg(args: argparse.Namespace) -> str | None:
    force_full = bool(getattr(args, "full", False))
    force_affected = bool(getattr(args, "affected", False))
    if force_full and force_affected:
        raise ValueError("Cannot pass both --full and --affected")
    if force_full:
        return "full"
    if force_affected:
        return "affected"
    raw = getattr(args, "scope", None)
    if raw:
        clean = str(raw).strip().lower()
        if clean not in ("full", "affected"):
            raise ValueError(f"Invalid verify scope '{raw}' (expected 'full' or 'affected')")
        return clean
    return None


def _execute_verify(args: argparse.Namespace, root: Path, worktree: Path) -> int:
    local_cli = root / "factory" / "cli.py"
    policy = load_repo_policy(root)
    verify_cfg = policy.get("verify") or {}
    standalone_out = Path(args.standalone_out).expanduser().resolve() if getattr(args, "standalone_out", None) else None
    allow_uncapped = bool(getattr(args, "uncapped_workers", False))
    scope_override = _resolve_verify_scope_arg(args)
    project_slug = getattr(args, "project", None) or resolve_project_slug(root)

    if local_cli.exists():
        cmd = [sys.executable, str(local_cli), "--root", str(root), "verify", args.job_id, "--worktree", str(worktree)]
        if args.base:
            cmd.extend(["--base", args.base])
        if args.no_baseline:
            cmd.append("--no-baseline")
        if args.timeout:
            cmd.extend(["--timeout", str(args.timeout)])
        if args.components:
            cmd.extend(["--components", args.components])
        if args.pytest_workers is not None:
            cmd.extend(["--pytest-workers", str(args.pytest_workers)])
        if args.no_xdist:
            cmd.append("--no-xdist")
        if args.vitest_workers is not None:
            cmd.extend(["--vitest-workers", str(args.vitest_workers)])
        if scope_override == "full":
            cmd.append("--full")
        elif scope_override == "affected":
            cmd.append("--affected")
        if standalone_out is not None:
            cmd.extend(["--standalone-out", str(standalone_out)])
        proc = subprocess.run(cmd, cwd=str(root))
        if standalone_out is None:
            sync_repo_to_db(root)
        return proc.returncode

    if verify_cfg.get("kind") == "dotnet":
        out = run_dotnet_verify(
            root=root,
            job_id=args.job_id,
            worktree=worktree,
            base_override=args.base,
            no_baseline=bool(args.no_baseline),
            vitest_workers=args.vitest_workers,
            timeout=int(args.timeout or verify_cfg.get("timeout") or 900),
            project_slug=project_slug,
            standalone_out=standalone_out,
            allow_uncapped_workers=allow_uncapped,
            scope=scope_override,
        )
        print(json.dumps(out))
        return 0 if out["status"] == "PASS" else 1

    if verify_cfg.get("kind") == "node-ts":
        comps_override = [c.strip() for c in args.components.split(",") if c.strip()] if args.components else None
        out = run_node_ts_verify(
            root=root,
            job_id=args.job_id,
            worktree=worktree,
            base_override=args.base,
            components_override=comps_override,
            no_baseline=bool(args.no_baseline),
            vitest_workers=args.vitest_workers,
            timeout=int(args.timeout or verify_cfg.get("timeout") or 900),
            project_slug=project_slug,
            standalone_out=standalone_out,
            allow_uncapped_workers=allow_uncapped,
            scope=scope_override,
        )
        print(json.dumps(out))
        return 0 if out["status"] == "PASS" else 1

    if verify_cfg.get("kind") == "python-ts":
        comps_override = [c.strip() for c in args.components.split(",") if c.strip()] if args.components else None
        p_workers = args.pytest_workers if args.pytest_workers is not None else ("0" if args.no_xdist else None)
        out = run_python_ts_verify(
            root=root,
            job_id=args.job_id,
            worktree=worktree,
            base_override=args.base,
            components_override=comps_override,
            no_baseline=bool(args.no_baseline),
            pytest_workers=p_workers,
            vitest_workers=args.vitest_workers,
            timeout=int(args.timeout or verify_cfg.get("timeout") or 900),
            project_slug=project_slug,
            standalone_out=standalone_out,
            allow_uncapped_workers=allow_uncapped,
            scope=scope_override,
        )
        print(json.dumps(out))
        return 0 if out["status"] == "PASS" else 1

    commands = list(verify_cfg.get("commands") or [])
    base = args.base or policy["base_branch"]
    store = RepoBoardStore(root, project_slug=project_slug)
    if standalone_out is None:
        store.get_job(args.job_id)
    job_dir = standalone_out if standalone_out is not None else (store.factory_dir / "jobs" / args.job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    verify_md = job_dir / "verify.md"
    verify_log = job_dir / "verify.log"

    head_proc = subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"], capture_output=True, text=True)
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else "HEAD"

    docs_only = False
    try:
        changed = git_diff_files(worktree, f"{base}...HEAD")
        docs_only = len(changed) > 0 and all(f.endswith(".md") or f.startswith("docs/") for f in changed)
    except subprocess.CalledProcessError:
        changed = []

    if docs_only:
        atomic_write_text(
            verify_md,
            f"VERDICT: PASS\n\nVerified commit `{head_sha}` in 0s (docs-only change; verify commands skipped).\n",
        )
        res = {"status": "PASS", "head_sha": head_sha, "errors": [], "duration_seconds": 0}
    else:
        res = run_generic_verify(
            worktree,
            commands,
            verify_md,
            verify_log,
            head_sha=head_sha,
            base=base,
            timeout=int(args.timeout or verify_cfg.get("timeout") or 600),
        )

    summary = {
        "status": res["status"],
        "head_sha": res["head_sha"],
        "regressions": [],
        "known_failures": 0,
        "pre_existing_unlisted": [],
        "errors": res.get("errors", []),
        "duration_seconds": res.get("duration_seconds", 0),
    }
    if standalone_out is not None:
        atomic_write_text(job_dir / "verify-summary.json", json.dumps(summary, indent=2) + "\n")
    else:
        store.update_job(args.job_id, lambda j: {**j, "verify": summary, "updated": utc_now_iso()})
        store.emit_event(args.job_id, "verify.completed", summary)
        sync_repo_to_db(store.root)
    print(json.dumps({"job_id": args.job_id, **summary, "verify_file": str(verify_md)}))
    return 0 if res["status"] == "PASS" else 1


def cmd_verify(args: argparse.Namespace) -> int:
    worktree = Path(args.worktree).expanduser().resolve()
    root = _resolve_repo_for_cli(args.root, args.project)
    project_slug = args.project or resolve_project_slug(root)
    scope_override = _resolve_verify_scope_arg(args)
    herdr_ctx = current_herdr_context()
    pane_id = str((herdr_ctx or {}).get("pane_id") or "")

    def _on_queue_wait(_active: list[dict[str, Any]]) -> None:
        if pane_id:
            report_job_metadata(
                pane_id,
                project_slug=project_slug,
                job_id=args.job_id,
                stage="verify",
                stage_label="verify(queued)",
            )

    remote_cfg = load_remote_config(root)
    force_local = bool(getattr(args, "local", False) or getattr(args, "standalone_out", None))
    target_machine = "" if force_local else str(getattr(args, "machine", None) or remote_cfg.get("verify_machine") or "").strip()

    if target_machine:
        m_status = check_remote_machine(root, target_machine)
        if not m_status["online"]:
            if m_status.get("fallback_to_local"):
                print(
                    f"[verify-remote] Machine '{target_machine}' unavailable ({m_status.get('error')}); falling back to local verify.",
                    file=sys.stderr,
                    flush=True,
                )
                target_machine = ""
            else:
                raise RemoteExecutionError(
                    m_status.get("error") or f"Remote verify machine '{target_machine}' is offline (pass --local to run locally)"
                )

    if target_machine:
        if pane_id:
            report_job_metadata(
                pane_id,
                project_slug=project_slug,
                job_id=args.job_id,
                stage="verify",
                stage_label=f"verify@{target_machine}",
            )
        comps_override = [c.strip() for c in args.components.split(",") if c.strip()] if args.components else None
        p_workers = args.pytest_workers if args.pytest_workers is not None else ("0" if args.no_xdist else None)
        out = run_remote_verify(
            root=root,
            job_id=args.job_id,
            worktree=worktree,
            machine_id=target_machine,
            base_override=args.base,
            no_baseline=bool(args.no_baseline),
            components_override=comps_override,
            pytest_workers=p_workers,
            vitest_workers=args.vitest_workers,
            timeout=args.timeout,
            no_queue=bool(getattr(args, "no_queue", False)),
            keep_pane=bool(getattr(args, "keep_pane", False)),
            project_slug=project_slug,
            on_queue_wait=_on_queue_wait,
            scope=scope_override,
        )
        print(json.dumps(out))
        rc = 0 if out.get("status") == "PASS" else 1
    elif getattr(args, "no_queue", False):
        if pane_id:
            report_job_metadata(pane_id, project_slug=project_slug, job_id=args.job_id, stage="verify")
        rc = _execute_verify(args, root, worktree)
    else:
        with acquire_verify_slot(project_slug, args.job_id, worktree, on_wait=_on_queue_wait):
            if pane_id:
                report_job_metadata(pane_id, project_slug=project_slug, job_id=args.job_id, stage="verify")
            rc = _execute_verify(args, root, worktree)

    if pane_id:
        report_job_metadata(
            pane_id,
            project_slug=project_slug,
            job_id=args.job_id,
            stage="verify",
            stage_label="verify(PASS)" if rc == 0 else "verify(FAIL)",
        )
    if rc != 0 and get_herdr_config().get("notify_verify_fail", True):
        notify(
            f"Factory: verify FAIL ({project_slug})",
            f"{args.job_id} failed verification",
            sound="request",
        )
    return rc


def cmd_verify_suite(args: argparse.Namespace) -> int:
    """Run the full verification suite explicitly on HEAD, a git ref, or a worktree (locally or remotely)."""
    root = _resolve_repo_for_cli(args.root, args.project)
    project_slug = args.project or resolve_project_slug(root)
    policy = load_repo_policy(root)
    verify_cfg = policy.get("verify") or {}

    if args.worktree and args.ref:
        raise ValueError("Cannot pass both --worktree and --ref")

    temp_wt: Path | None = None
    try:
        if args.worktree:
            worktree = Path(args.worktree).expanduser().resolve()
            if not worktree.exists():
                raise FileNotFoundError(f"Worktree path does not exist: {worktree}")
        elif args.ref:
            token = secrets.token_hex(4)
            temp_wt = root / ".worktrees" / f".suite-{token}"
            temp_wt.parent.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                ["git", "-C", str(root), "worktree", "add", "--detach", str(temp_wt), args.ref],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Failed to create temporary worktree for ref '{args.ref}': {proc.stderr.strip()}")
            worktree = temp_wt
        else:
            worktree = root

        head_proc = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        head_sha = head_proc.stdout.strip()
        short_sha = head_sha[:8]
        suite_id = f"suite-{short_sha}"

        ts_label = dt.datetime.now(dt.UTC).strftime("%Y%m%d-%H%M%S")
        custom_out = bool(getattr(args, "out", None))
        out_dir = (
            Path(args.out).expanduser().resolve()
            if custom_out
            else (root / "factory" / "suite-runs" / f"{ts_label}-{short_sha}")
        )
        out_dir.mkdir(parents=True, exist_ok=True)

        if args.components:
            comps_override = [c.strip() for c in args.components.split(",") if c.strip()]
        elif verify_cfg.get("kind") == "python-ts":
            configured = [str(c).strip() for c in (verify_cfg.get("components") or ["backend", "frontend"]) if str(c).strip()]
            comps_override = [c for c in configured if (worktree / c).exists()] or configured
        elif verify_cfg.get("kind") == "node-ts":
            raw_comps = verify_cfg.get("components") or []
            names: list[str] = []
            for item in raw_comps:
                if isinstance(item, str) and item.strip():
                    names.append(item.strip())
                elif isinstance(item, dict):
                    nm = str(item.get("name") or item.get("dir") or "").strip()
                    rel = str(item.get("dir") or nm).strip().strip("/")
                    if nm and (worktree / rel).exists():
                        names.append(nm)
            comps_override = names or None
        else:
            comps_override = None

        remote_cfg = load_remote_config(root)
        force_local = bool(getattr(args, "local", False))
        target_machine = "" if force_local else str(getattr(args, "machine", None) or remote_cfg.get("verify_machine") or "").strip()

        if target_machine:
            m_status = check_remote_machine(root, target_machine)
            if not m_status["online"]:
                if m_status.get("fallback_to_local"):
                    print(
                        f"[verify-suite] Machine '{target_machine}' unavailable ({m_status.get('error')}); falling back to local full suite.",
                        file=sys.stderr,
                        flush=True,
                    )
                    target_machine = ""
                else:
                    raise RemoteExecutionError(
                        m_status.get("error")
                        or f"Remote verify machine '{target_machine}' is offline (pass --local to run locally)"
                    )

        p_workers = args.pytest_workers if args.pytest_workers is not None else ("0" if args.no_xdist else None)

        if target_machine:
            out = run_remote_verify(
                root=root,
                job_id=suite_id,
                worktree=worktree,
                machine_id=target_machine,
                base_override=args.base,
                no_baseline=bool(args.no_baseline),
                components_override=comps_override,
                pytest_workers=p_workers,
                vitest_workers=args.vitest_workers,
                timeout=args.timeout,
                no_queue=bool(getattr(args, "no_queue", False)),
                keep_pane=bool(getattr(args, "keep_pane", False)),
                project_slug=project_slug,
                scope="full",
                standalone_out=out_dir,
            )
            print(json.dumps(out))
            rc = 0 if out.get("status") == "PASS" else 1
        else:
            exec_args = argparse.Namespace(
                job_id=suite_id,
                project=project_slug,
                base=args.base,
                no_baseline=bool(args.no_baseline),
                timeout=args.timeout,
                components=",".join(comps_override) if comps_override else None,
                pytest_workers=args.pytest_workers,
                no_xdist=bool(args.no_xdist),
                vitest_workers=args.vitest_workers,
                standalone_out=str(out_dir),
                uncapped_workers=False,
                full=True,
                affected=False,
                scope="full",
            )
            if getattr(args, "no_queue", False):
                rc = _execute_verify(exec_args, root, worktree)
            else:
                with acquire_verify_slot(project_slug, suite_id, worktree):
                    rc = _execute_verify(exec_args, root, worktree)

        latest_md = root / "factory" / "suite-runs" / "latest.md"
        verify_md = out_dir / "verify.md"
        if not custom_out and verify_md.exists():
            atomic_write_text(latest_md, verify_md.read_text(encoding="utf-8", errors="replace"))

        if rc != 0 and get_herdr_config().get("notify_verify_fail", True):
            notify(
                f"Factory: full suite FAIL ({project_slug})",
                f"verify-suite ({short_sha}) failed",
                sound="request",
            )
        return rc
    finally:
        if temp_wt is not None and temp_wt.exists():
            subprocess.run(
                ["git", "-C", str(root), "worktree", "remove", "--force", str(temp_wt)],
                capture_output=True,
                text=True,
            )
