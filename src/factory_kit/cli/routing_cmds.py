"""Multi-runtime routing, worker dispatch, and remote machine inspection CLI commands."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from factory_kit.cli.common import _resolve_repo_for_cli
from factory_kit.dispatch import dispatch_role, parse_route_overrides, plan_route
from factory_kit.remote import inspect_all_machines


def cmd_plan_route(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    overrides = parse_route_overrides(args.route)
    out = plan_route(
        root,
        job_id=args.job_id,
        profile=args.profile,
        route_overrides=overrides or None,
        save=bool(args.save),
    )
    print(json.dumps(out, indent=2))
    return 0 if out.get("ready") else 1


def cmd_set_route(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    overrides = parse_route_overrides(args.route)
    out = plan_route(
        root,
        job_id=args.job_id,
        profile=args.profile,
        route_overrides=overrides or None,
        save=True,
    )
    print(json.dumps(out, indent=2))
    return 0 if out.get("ready") else 1


def cmd_dispatch(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    overrides = parse_route_overrides(args.route)
    picked = [p.strip() for p in args.picked_reviewers.split(",") if p.strip()] if args.picked_reviewers else None
    keep_pane: bool | None = True if args.keep_pane else (False if args.close_pane else None)
    show_tab: bool | None = True if args.show_tab else None
    out = dispatch_role(
        root,
        args.job_id,
        role=args.role,
        round_num=args.round,
        worktree=Path(args.worktree) if args.worktree else None,
        profile=args.profile,
        route_overrides=overrides or None,
        picked_reviewers=picked,
        extra_note=args.note,
        timeout_s=args.timeout,
        keep_pane=keep_pane,
        show_tab=show_tab,
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(out, indent=2))
    return 0 if out.get("ok") else 1


def cmd_machines(args: argparse.Namespace) -> int:
    root: Path | None = None
    try:
        root = _resolve_repo_for_cli(args.root, args.project)
    except Exception:
        root = None
    out = inspect_all_machines(root)
    if args.json:
        print(json.dumps(out, indent=2))
        return 0
    if not out["machines"]:
        print("No remote machines configured in ~/.factory-kit/config.toml, factory/config.json, or `hc machine ls`.")
        return 0
    if out["project_verify_machine"]:
        print(f"Project default verify machine: {out['project_verify_machine']}")
    for m in out["machines"]:
        state = "online" if m["online"] else m["status"]
        rp = f" | root={m['project_root_path']}" if m.get("project_root_path") else ""
        pw = f" | pytest={m['pytest_workers']}" if m.get("pytest_workers") else ""
        print(f"  - {m['id']} (hc={m['hc_machine']}): {state}{pw}{rp}")
    return 0
