"""Job lifecycle, review, check, gate, lock, auth, and guardrail CLI commands."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from factory_kit.cli.common import _resolve_repo_for_cli
from factory_kit.dispatch import parse_route_overrides
from factory_kit.guard import run_guard_stdin
from factory_kit.workflow import (
    workflow_add_check,
    workflow_auth_refresh,
    workflow_check_evidence_ready,
    workflow_check_known_failures,
    workflow_check_spec_gate,
    workflow_close_round,
    workflow_init_job,
    workflow_lock_acquire,
    workflow_lock_record_pids,
    workflow_lock_release,
    workflow_plan_review,
    workflow_risk_gate,
    workflow_set_review,
    workflow_transition,
    workflow_update_check,
    workflow_verify_all,
)


def cmd_init_job(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    route_overrides = parse_route_overrides(args.route)
    out = workflow_init_job(
        root,
        slug=args.slug,
        title=args.title,
        idea_slug=args.idea_slug,
        idea_n=args.idea_n,
        idea_m=args.idea_m,
        feature_file=args.feature_file,
        feature=args.feature,
        ui=bool(args.ui),
        profile=args.profile,
        route_overrides=route_overrides or None,
    )
    print(json.dumps(out))
    return 0


def cmd_transition(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_transition(
        root,
        job_id=args.job_id,
        stage=args.stage,
        round_num=args.round,
        decision=args.decision,
        pr=args.pr,
        draft_pr=args.draft_pr,
        note=args.note,
        clear_note=bool(args.clear_note),
        skip_gate=args.skip_gate,
    )
    print(json.dumps(out))
    return 0


def cmd_set_review(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_set_review(root, args.job_id, args.reviewer, args.verdict)
    print(json.dumps(out))
    return 0


def cmd_close_round(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_close_round(root, args.job_id, head_sha=args.head_sha)
    print(json.dumps(out))
    return 0


def cmd_add_check(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_add_check(root, args.job_id, args.ac, args.text, args.how)
    print(json.dumps(out))
    return 0


def cmd_update_check(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_update_check(root, args.job_id, args.ac, args.status, note=args.note)
    print(json.dumps(out))
    return 0


def cmd_verify_check(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_update_check(root, args.job_id, args.ac, "verified", note=args.note)
    print(json.dumps(out))
    return 0


def cmd_fail_check(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_update_check(root, args.job_id, args.ac, "failed", note=args.note)
    print(json.dumps(out))
    return 0


def cmd_verify_all(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_verify_all(root, args.job_id, note=args.note)
    print(json.dumps(out))
    return 0


def cmd_check_spec_gate(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_check_spec_gate(root, args.job_id)
    print(json.dumps(out))
    return 0


def cmd_plan_review(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_plan_review(root, args.job_id, Path(args.worktree), args.round, base_override=args.base)
    print(json.dumps(out))
    return 0


def cmd_risk_gate(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_risk_gate(root, args.job_id, Path(args.worktree), base_override=args.base)
    print(json.dumps(out))
    return 0


def cmd_check_known_failures(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    stdin_text = sys.stdin.read() if args.stdin else None
    out = workflow_check_known_failures(root, tests=args.tests, component=args.component, stdin_text=stdin_text)
    print(json.dumps(out))
    return 0


def cmd_check_evidence_ready(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    out = workflow_check_evidence_ready(root)
    print(json.dumps(out))
    return 0


def cmd_lock_acquire(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    rc, out = workflow_lock_acquire(
        root,
        job_id=args.job_id,
        agent=args.agent,
        owner_pid=args.owner_pid,
        stale_seconds=int(args.stale_seconds),
    )
    print(json.dumps(out))
    return rc


def cmd_lock_record_pids(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    pids = [int(p.strip()) for p in args.pids.split(",") if p.strip()]
    out = workflow_lock_record_pids(root, job_id=args.job_id, pids=pids)
    print(json.dumps(out))
    return 0


def cmd_lock_release(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    rc, out = workflow_lock_release(
        root,
        job_id=args.job_id,
        kill_servers=bool(args.kill_servers),
        force=bool(args.force),
    )
    print(json.dumps(out))
    return rc


def cmd_auth_refresh(args: argparse.Namespace) -> int:
    root = _resolve_repo_for_cli(args.root, args.project)
    rc, out = workflow_auth_refresh(
        root,
        role=args.role,
        base_url=args.base_url,
        out_path_arg=args.out,
    )
    if out:
        print(json.dumps(out))
    return rc


def cmd_guard(args: argparse.Namespace) -> int:
    return run_guard_stdin(runtime=getattr(args, "runtime", "auto"))
