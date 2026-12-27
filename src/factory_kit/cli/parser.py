"""CLI argument parser, command dispatch table, and `main()` entry point."""

from __future__ import annotations

import argparse
import json
import sys

from factory_kit.adapters.herdr import HerdrError
from factory_kit.adapters.tracker.base import TrackerError
from factory_kit.cli.common import parse_bool_flag
from factory_kit.cli.routing_cmds import cmd_dispatch, cmd_machines, cmd_plan_route, cmd_set_route
from factory_kit.cli.setup_cmds import (
    cmd_cleanup,
    cmd_daemon,
    cmd_doctor,
    cmd_herdr,
    cmd_ingest,
    cmd_init,
    cmd_install,
    cmd_list_checks,
    cmd_open,
    cmd_register,
    cmd_search,
    cmd_serve,
    cmd_stats,
    cmd_version,
)
from factory_kit.cli.tracker_cmds import cmd_sync, cmd_tracker
from factory_kit.cli.usage_cmds import cmd_usage, cmd_usage_hook, cmd_usage_scan
from factory_kit.cli.verify_cmds import cmd_verify, cmd_verify_suite
from factory_kit.cli.workflow_cmds import (
    cmd_add_check,
    cmd_auth_refresh,
    cmd_check_evidence_ready,
    cmd_check_known_failures,
    cmd_check_spec_gate,
    cmd_close_round,
    cmd_fail_check,
    cmd_guard,
    cmd_init_job,
    cmd_lock_acquire,
    cmd_lock_record_pids,
    cmd_lock_release,
    cmd_plan_review,
    cmd_risk_gate,
    cmd_set_review,
    cmd_transition,
    cmd_update_check,
    cmd_verify_all,
    cmd_verify_check,
)
from factory_kit.dispatch import VALID_ROLES
from factory_kit.version import format_version_string


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="factory-kit", description="Shared multi-project factory control plane")
    parser.add_argument("--version", action="version", version=format_version_string())
    parser.add_argument("--root", help="Explicit target repository root")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ver = sub.add_parser("version", help="Show installed factory-kit version, commit SHA, and optional remote sync status")
    p_ver.add_argument("--remotes", action="store_true", help="Also query configured remote `hc` machines and compare commits")
    p_ver.add_argument("--project", help="Optional project slug for project-specific remote machine binary overrides")
    p_ver.add_argument("--json", action="store_true", help="Output structured JSON")

    p_init = sub.add_parser("init", help="Auto-detect stack/forge and initialize factory/ in a repo")
    p_init.add_argument("path", nargs="?", default=".", help="Target repo path (default: .)")
    p_init.add_argument("--stack", choices=("python-ts", "dotnet", "generic"))
    p_init.add_argument("--forge", choices=("github", "azure", "manual"))
    p_init.add_argument("--base", help="Base branch (e.g. origin/dev or origin/main)")
    p_init.add_argument("--slug")
    p_init.add_argument("--name")
    p_init.add_argument("--with-adr", action="store_true", help="Create docs/adr/TEMPLATE.md and README.md if missing")
    p_init.add_argument("--local", action="store_true", help="Also copy .claude/agents and skills into the repo")
    p_init.add_argument("--no-exclude", action="store_true", help="Do not update .git/info/exclude")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config.json / project.md")

    p_reg = sub.add_parser("register", help="Register an existing factory repo into ~/.factory-kit without editing it")
    p_reg.add_argument("path")
    p_reg.add_argument("--slug")
    p_reg.add_argument("--name")
    p_reg.add_argument("--stack", choices=("python-ts", "dotnet", "generic"))
    p_reg.add_argument("--forge", choices=("github", "azure", "manual"))
    p_reg.add_argument("--base")

    p_ins = sub.add_parser("install", help="Install shared agents, skill, and guard hook globally")
    p_ins.add_argument("--target", choices=("claude", "antigravity", "all"), default="claude")
    p_ins.add_argument("--claude-dir", help="Target Claude config dir (default: ~/.claude)")
    p_ins.add_argument(
        "--antigravity-dir",
        help="Target Antigravity plugin dir (default: ~/.gemini/config/plugins/factory-kit)",
    )
    p_ins.add_argument("--hook-command", help="Override guard command placed in hook configs")
    p_ins.add_argument("--dry-run", action="store_true")

    sub.add_parser("doctor", help="Check local toolchains, DB health, and Claude setup")

    p_ing = sub.add_parser("ingest", help="Re-ingest board.json + events.jsonl into the shared database")
    p_ing.add_argument("--project")

    p_srv = sub.add_parser("serve", help="Run FastAPI dashboard + live SSE server")
    p_srv.add_argument("--host")
    p_srv.add_argument("--port", type=int)
    p_srv.add_argument("--database-url")
    p_srv.add_argument("--no-watch", action="store_true")

    p_dm = sub.add_parser("daemon", help="Manage macOS launchd background service for `factory-kit serve`")
    dm_sub = p_dm.add_subparsers(dest="daemon_action", required=True)
    p_dm_ins = dm_sub.add_parser("install", help="Install and start launchd service")
    p_dm_ins.add_argument("--host")
    p_dm_ins.add_argument("--port", type=int)
    p_dm_ins.add_argument("--database-url")
    dm_sub.add_parser("uninstall", help="Stop and remove launchd service")
    dm_sub.add_parser("restart", help="Restart launchd service")
    dm_sub.add_parser("status", help="Show daemon status and health")
    p_dm_log = dm_sub.add_parser("logs", help="View daemon stdout/stderr logs")
    p_dm_log.add_argument("--lines", type=int, default=100)
    p_dm_log.add_argument("--stream", choices=("stderr", "stdout"), default="stderr")
    p_dm_log.add_argument("--follow", "-f", action="store_true")

    p_open = sub.add_parser("open", help="Open the running dashboard in default browser")
    p_open.add_argument("--host")
    p_open.add_argument("--port", type=int)

    p_hd = sub.add_parser("herdr", help="Herdr integration and Companion Mod helpers")
    hd_sub = p_hd.add_subparsers(dest="herdr_action", required=True)
    hd_sub.add_parser("status", help="Show Herdr connection and live agent list")
    p_hd_ins = hd_sub.add_parser("install-mod", help="Install the Factory Kit Companion Mod into Herdr.app")
    p_hd_ins.add_argument("--herdr-app-home", help="Target Herdr.app config directory (default: ~/.config/herdr-app)")
    p_hd_ins.add_argument("--api-base", help="Override daemon URL stored in mod config.json")
    p_hd_ins.add_argument("--no-check", action="store_true", help="Skip running `herdr-app check` after install")
    p_hd_un = hd_sub.add_parser("uninstall-mod", help="Remove the Factory Kit Companion Mod from Herdr.app")
    p_hd_un.add_argument("--herdr-app-home", help="Target Herdr.app config directory (default: ~/.config/herdr-app)")
    p_hd_ms = hd_sub.add_parser("mod-status", help="Show Factory Kit Companion Mod installation status")
    p_hd_ms.add_argument("--herdr-app-home", help="Target Herdr.app config directory (default: ~/.config/herdr-app)")

    p_st = sub.add_parser("stats", help="Show cross-project job statistics")
    p_st.add_argument("--project")
    p_st.add_argument("--json", action="store_true")

    p_us = sub.add_parser("usage", help="Show LLM token usage and API-equivalent USD estimates per model/job")
    p_us.add_argument("job_id", nargs="?", help="Optional job ID for detailed per-model and per-role breakdown")
    p_us.add_argument("--project", help="Restrict summary or locate job in one project slug")
    p_us.add_argument("--sync", action="store_true", help="Scan local Claude Code, Codex, and Pi transcripts before reporting")
    p_us.add_argument("--rebuild", action="store_true", help="Replace existing usage.json records cleanly during --sync")
    p_us.add_argument("--json", action="store_true", help="Output structured JSON")

    p_uh = sub.add_parser("usage-hook", help="Internal Stop/SubagentStop hook handler capturing token usage from stdin")
    p_uh.add_argument("--runtime", choices=("claude", "antigravity", "agy"), default="claude")

    p_usc = sub.add_parser("usage-scan", help="Internal: scan local runtime transcripts for one dispatch and emit JSON records")
    p_usc.add_argument("--kind", required=True, choices=("claude", "codex", "pi", "agy"))
    p_usc.add_argument("--cwd", required=True)
    p_usc.add_argument("--role", required=True)
    p_usc.add_argument("--round", type=int, default=0)
    p_usc.add_argument("--job-id")
    p_usc.add_argument("--since")
    p_usc.add_argument("--until")

    p_cl = sub.add_parser("cleanup", help="Safely remove merged local (and optional remote) factory worktrees")
    p_cl.add_argument("--project", help="Target one registered project slug")
    p_cl.add_argument("--all-projects", action="store_true", help="Clean across all registered projects")
    p_cl.add_argument("--include-failed", action="store_true", help="Also remove worktrees of failed jobs")
    p_cl.add_argument("--remote", action="store_true", help="Also prune completed fk-dispatch-* worktrees on online remote machines")
    p_cl.add_argument("--delete-branches", action="store_true", help="Also safe-delete merged local factory/* branches (`git branch -d`)")
    p_cl.add_argument("--dry-run", action="store_true", help="Preview what would be removed without making changes")
    p_cl.add_argument("--json", action="store_true", help="Output structured JSON")

    p_lc = sub.add_parser("list-checks", help="List open/failed manual checks across projects")
    p_lc.add_argument("--project")
    p_lc.add_argument("--status", choices=("open", "all"), default="open")
    p_lc.add_argument("--json", action="store_true")

    p_ij = sub.add_parser("init-job", help="Create a new factory job in board.json")
    p_ij.add_argument("--project")
    p_ij.add_argument("--slug", required=True)
    p_ij.add_argument("--title", required=True)
    p_ij.add_argument("--idea-slug")
    p_ij.add_argument("--idea-n", type=int)
    p_ij.add_argument("--idea-m", type=int)
    p_ij.add_argument("--feature-file")
    p_ij.add_argument("--feature")
    p_ij.add_argument("--ui", action="store_true")
    p_ij.add_argument("--profile", help="Optional multi-runtime routing profile (e.g. inline, cross-review)")
    p_ij.add_argument("--route", action="append", help="Per-role runtime override (e.g. principal=codex,builder=agy-gemini)")

    p_plrt = sub.add_parser("plan-route", help="Resolve role->runtime routing plan and run preflight checks")
    p_plrt.add_argument("job_id", nargs="?")
    p_plrt.add_argument("--project")
    p_plrt.add_argument("--profile", help="Override routing profile name")
    p_plrt.add_argument("--route", action="append", help="Override role=runtime (repeatable or comma-separated)")
    p_plrt.add_argument("--save", action="store_true", help="Persist resolved route to JOB/route.json and board.json")

    p_srt = sub.add_parser("set-route", help="Persist routing profile/overrides for a job (e.g. at spec-review or rework)")
    p_srt.add_argument("job_id")
    p_srt.add_argument("--project")
    p_srt.add_argument("--profile", help="Routing profile name")
    p_srt.add_argument("--route", action="append", help="Override role=runtime (repeatable or comma-separated)")

    p_disp = sub.add_parser("dispatch", help="Dispatch one factory role to an external CLI runtime via Herdr (`hc`)")
    p_disp.add_argument("job_id")
    p_disp.add_argument("--role", required=True, help=f"Factory role ({', '.join(VALID_ROLES)})")
    p_disp.add_argument("--round", type=int, help="Round number (0 for spec_writer, 1+ for build/review)")
    p_disp.add_argument("--worktree", help="Worktree path (required for build/review roles; defaults to job.worktree)")
    p_disp.add_argument("--project")
    p_disp.add_argument("--profile", help="Temporary routing profile override for this dispatch")
    p_disp.add_argument("--route", action="append", help="Temporary role=runtime override for this dispatch")
    p_disp.add_argument("--picked-reviewers", help="Comma-separated picked reviewers list (passed into review brief)")
    p_disp.add_argument("--note", help="Optional one-line note appended to the brief")
    p_disp.add_argument("--timeout", type=int, help="Override dispatch timeout in seconds")
    p_disp.add_argument("--keep-pane", action="store_true", help="Keep the Herdr terminal alive after completion")
    p_disp.add_argument("--close-pane", action="store_true", help="Force-close the Herdr terminal after completion")
    p_disp.add_argument("--show-tab", action="store_true", help="Promote background child terminal into a visible Herdr tab")
    p_disp.add_argument("--dry-run", action="store_true", help="Generate brief and print launch plan without invoking hc")

    p_tr = sub.add_parser("transition", help="Transition a job stage and log duration/event")
    p_tr.add_argument("job_id")
    p_tr.add_argument("--project")
    p_tr.add_argument("--stage", required=True)
    p_tr.add_argument("--round", type=int)
    p_tr.add_argument("--decision")
    p_tr.add_argument("--pr")
    p_tr.add_argument("--draft-pr", type=parse_bool_flag)
    p_tr.add_argument("--note")
    p_tr.add_argument("--clear-note", action="store_true")
    p_tr.add_argument("--skip-gate")

    p_sr = sub.add_parser("set-review", help="Record reviewer verdict on current round")
    p_sr.add_argument("job_id")
    p_sr.add_argument("--project")
    p_sr.add_argument("--reviewer", required=True)
    p_sr.add_argument("--verdict", required=True)

    p_cr = sub.add_parser("close-round", help="Close current review round into history")
    p_cr.add_argument("job_id")
    p_cr.add_argument("--project")
    p_cr.add_argument("--head-sha")

    p_ac = sub.add_parser("add-check", help="Register a post-build manual check on a job")
    p_ac.add_argument("job_id")
    p_ac.add_argument("--project")
    p_ac.add_argument("--ac", required=True)
    p_ac.add_argument("--text", required=True)
    p_ac.add_argument("--how", required=True)

    p_uc = sub.add_parser("update-check", help="Update a manual check status")
    p_uc.add_argument("job_id")
    p_uc.add_argument("--project")
    p_uc.add_argument("--ac", required=True)
    p_uc.add_argument("--status", required=True)
    p_uc.add_argument("--note")

    p_vc = sub.add_parser("verify-check", help="Mark one open check verified")
    p_vc.add_argument("job_id")
    p_vc.add_argument("ac")
    p_vc.add_argument("--project")
    p_vc.add_argument("--note")

    p_fc = sub.add_parser("fail-check", help="Mark one check failed")
    p_fc.add_argument("job_id")
    p_fc.add_argument("ac")
    p_fc.add_argument("--project")
    p_fc.add_argument("--note")

    p_va = sub.add_parser("verify-all", help="Mark all open checks on a job verified")
    p_va.add_argument("job_id")
    p_va.add_argument("--project")
    p_va.add_argument("--note")

    p_sg = sub.add_parser("check-spec-gate", help="Evaluate whether a job auto-advances past spec-review")
    p_sg.add_argument("job_id")
    p_sg.add_argument("--project")

    p_pr = sub.add_parser("plan-review", help="Deterministically pick reviewers for round N")
    p_pr.add_argument("job_id")
    p_pr.add_argument("--project")
    p_pr.add_argument("--worktree", required=True)
    p_pr.add_argument("--round", type=int, required=True)
    p_pr.add_argument("--base")

    p_rg = sub.add_parser("risk-gate", help="Run deterministic risk gate and write decision.md")
    p_rg.add_argument("job_id")
    p_rg.add_argument("--project")
    p_rg.add_argument("--worktree", required=True)
    p_rg.add_argument("--base")

    p_kf = sub.add_parser("check-known-failures", help="Match failed test IDs against known-failures.txt")
    p_kf.add_argument("--project")
    p_kf.add_argument("--component")
    p_kf.add_argument("--tests", nargs="*")
    p_kf.add_argument("--stdin", action="store_true")

    p_sy = sub.add_parser("sync", help="Sync PR states across registered repos")
    p_sy.add_argument("--project")
    p_sy.add_argument("--dry-run", action="store_true")
    p_sy.add_argument("--mark-merged")
    p_sy.add_argument("--pr")

    p_tr_cmd = sub.add_parser("tracker", help="Sync ADR tasks and slice specs with external ticket trackers (ClickUp, Monday)")
    tr_sub = p_tr_cmd.add_subparsers(dest="tracker_action", required=True)

    p_tr_st = tr_sub.add_parser("status", help="Show tracker configuration and link counts for a project")
    p_tr_st.add_argument("--project")

    p_tr_md = tr_sub.add_parser("mode", help="Switch tracker sync_mode between auto and manual")
    p_tr_md.add_argument("sync_mode", choices=("auto", "manual"))
    p_tr_md.add_argument("--project")

    p_tr_di = tr_sub.add_parser("discover", help="Read-only discovery of remote tracker lists/boards and statuses")
    p_tr_di.add_argument("--project")
    p_tr_di.add_argument("--workspace-id")

    p_tr_in = tr_sub.add_parser("inspect", help="Inspect remote tracker list/board and print valid status names")
    p_tr_in.add_argument("--project")

    p_tr_pl = tr_sub.add_parser("pull", help="Pull a ClickUp/Monday ticket into a new factory job (or backlog)")
    p_tr_pl.add_argument("ticket", help="ClickUp/Monday task URL or external ID")
    p_tr_pl.add_argument("--project")
    p_tr_pl.add_argument("--slug", help="Override generated job slug")
    p_tr_pl.add_argument("--backlog", action="store_true", help="Append to factory/backlog.md instead of init-job")
    p_tr_pl.add_argument("--dry-run", action="store_true", help="Preview extracted ticket markdown without writing")

    p_tr_sy = tr_sub.add_parser("sync", help="Sync ADR parent tasks and slice/standalone job specs to tracker")
    p_tr_sy.add_argument("--project")
    p_tr_sy.add_argument("--job", help="Sync only a single job ID (and its parent ADR if multi-slice)")
    p_tr_sy.add_argument("--active-only", action="store_true", help="Only sync jobs not yet merged/failed")
    p_tr_sy.add_argument("--dry-run", action="store_true", help="Preview tasks/subtasks without calling write APIs")
    p_tr_sy.add_argument("--force", action="store_true", help="Force update even when content hash is unchanged")
    p_tr_sy.add_argument("--recreate", action="store_true", help="Recreate remote task if linked external_id is 404")

    p_tr_lk = tr_sub.add_parser("link", help="Link an existing tracker task ID to a job")
    p_tr_lk.add_argument("job_id")
    p_tr_lk.add_argument("external_id")
    p_tr_lk.add_argument("--url")
    p_tr_lk.add_argument("--parent-id")
    p_tr_lk.add_argument("--project")

    p_tr_la = tr_sub.add_parser("link-adr", help="Link an existing tracker task ID to an idea ADR")
    p_tr_la.add_argument("idea_slug")
    p_tr_la.add_argument("external_id")
    p_tr_la.add_argument("--url")
    p_tr_la.add_argument("--project")

    p_vf = sub.add_parser("verify", help="Run verification suite for a job (affected or full; locally or on a remote hc machine)")
    p_vf.add_argument("job_id")
    p_vf.add_argument("--worktree", required=True)
    p_vf.add_argument("--project")
    p_vf.add_argument("--base")
    p_vf.add_argument("--no-baseline", action="store_true")
    p_vf.add_argument("--timeout", type=int)
    p_vf.add_argument("--components", help="Comma-separated components override")
    p_vf.add_argument("--pytest-workers", help="Pass pytest -n workers")
    p_vf.add_argument("--no-xdist", action="store_true", help="Disable pytest-xdist (-n 0)")
    p_vf.add_argument("--vitest-workers", help="Pass vitest --maxWorkers")
    p_vf.add_argument("--scope", choices=("full", "affected"), help="Override verify scope (default from factory/config.json, else full)")
    p_vf.add_argument("--full", action="store_true", help="Shorthand for --scope full (run complete test suites)")
    p_vf.add_argument("--affected", action="store_true", help="Shorthand for --scope affected (run only tests affected by diff)")
    p_vf.add_argument("--no-queue", action="store_true", help="Bypass cross-repo Global Verify Queue")
    p_vf.add_argument("--machine", help="Run verification on a configured remote `hc` machine")
    p_vf.add_argument("--local", action="store_true", help="Force local verification even if remote.verify_machine is set")
    p_vf.add_argument("--keep-pane", action="store_true", help="Keep remote verify hc terminal alive after completion")
    p_vf.add_argument("--standalone-out", help="Internal: write verify.md/log/summary into a standalone dir without board.json mutation")
    p_vf.add_argument("--uncapped-workers", action="store_true", help="Internal: honor remote machine worker overrides")

    p_vs = sub.add_parser("verify-suite", help="Explicitly run the full test suite on HEAD, a git ref, or a worktree (locally or remotely)")
    p_vs.add_argument("--project")
    p_vs.add_argument("--worktree", help="Run full suite on an existing worktree path (default: repo root)")
    p_vs.add_argument("--ref", help="Checkout a temporary detached worktree at this git ref (e.g. origin/dev) and run full suite")
    p_vs.add_argument("--base", help="Base ref for baseline comparison (default: policy.base_branch)")
    p_vs.add_argument("--components", help="Comma-separated components to run (default: all configured components)")
    p_vs.add_argument("--no-baseline", action="store_true", help="Skip baseline re-check (compare against known-failures.txt only)")
    p_vs.add_argument("--timeout", type=int)
    p_vs.add_argument("--pytest-workers", help="Pass pytest -n workers")
    p_vs.add_argument("--no-xdist", action="store_true", help="Disable pytest-xdist (-n 0)")
    p_vs.add_argument("--vitest-workers", help="Pass vitest --maxWorkers")
    p_vs.add_argument("--machine", help="Run full suite on a configured remote `hc` machine")
    p_vs.add_argument("--local", action="store_true", help="Force local full suite even if remote.verify_machine is set")
    p_vs.add_argument("--no-queue", action="store_true", help="Bypass cross-repo Global Verify Queue")
    p_vs.add_argument("--keep-pane", action="store_true", help="Keep remote verify hc terminal alive after completion")
    p_vs.add_argument("--out", help="Write suite report into this directory instead of factory/suite-runs/<timestamp>-<sha>")

    p_mc = sub.add_parser("machines", help="Inspect configured remote machines and live `hc machine ls` status")
    p_mc.add_argument("--project")
    p_mc.add_argument("--json", action="store_true")

    p_ce = sub.add_parser("check-evidence-ready", help="Check whether valid Playwright storageState exists")
    p_ce.add_argument("--project")

    p_la = sub.add_parser("lock-acquire", help="Acquire singleton local app lock")
    p_la.add_argument("job_id")
    p_la.add_argument("--agent", required=True)
    p_la.add_argument("--owner-pid", type=int)
    p_la.add_argument("--stale-seconds", type=int, default=3600)
    p_la.add_argument("--project")

    p_lp = sub.add_parser("lock-record-pids", help="Record started app server PIDs in factory/app.lock")
    p_lp.add_argument("job_id")
    p_lp.add_argument("--pids", required=True)
    p_lp.add_argument("--project")

    p_lr = sub.add_parser("lock-release", help="Release singleton local app lock")
    p_lr.add_argument("job_id")
    p_lr.add_argument("--kill-servers", action="store_true")
    p_lr.add_argument("--force", action="store_true")
    p_lr.add_argument("--project")

    p_ar = sub.add_parser("auth-refresh", help="Refresh Playwright storageState using factory/auth-refresh.mjs")
    p_ar.add_argument("--role", default="admin")
    p_ar.add_argument("--base-url", default="http://localhost:5180")
    p_ar.add_argument("--out")
    p_ar.add_argument("--project")

    p_gd = sub.add_parser("guard", help="Run PreToolUse guardrail hook from stdin")
    p_gd.add_argument("--runtime", choices=("auto", "claude", "antigravity"), default="auto")

    p_se = sub.add_parser("search", help="Full-text search across persisted job artifacts (SQLite FTS5)")
    p_se.add_argument("query", help="Search keywords or quoted phrases")
    p_se.add_argument("--project", help="Restrict search to one project slug")
    p_se.add_argument("--limit", type=int, default=20)
    return parser


DISPATCH = {
    "version": cmd_version,
    "init": cmd_init,
    "register": cmd_register,
    "install": cmd_install,
    "doctor": cmd_doctor,
    "ingest": cmd_ingest,
    "serve": cmd_serve,
    "daemon": cmd_daemon,
    "open": cmd_open,
    "herdr": cmd_herdr,
    "stats": cmd_stats,
    "usage": cmd_usage,
    "usage-hook": cmd_usage_hook,
    "usage-scan": cmd_usage_scan,
    "cleanup": cmd_cleanup,
    "list-checks": cmd_list_checks,
    "init-job": cmd_init_job,
    "plan-route": cmd_plan_route,
    "set-route": cmd_set_route,
    "dispatch": cmd_dispatch,
    "transition": cmd_transition,
    "set-review": cmd_set_review,
    "close-round": cmd_close_round,
    "add-check": cmd_add_check,
    "update-check": cmd_update_check,
    "verify-check": cmd_verify_check,
    "fail-check": cmd_fail_check,
    "verify-all": cmd_verify_all,
    "check-spec-gate": cmd_check_spec_gate,
    "plan-review": cmd_plan_review,
    "risk-gate": cmd_risk_gate,
    "check-known-failures": cmd_check_known_failures,
    "sync": cmd_sync,
    "tracker": cmd_tracker,
    "search": cmd_search,
    "verify": cmd_verify,
    "verify-suite": cmd_verify_suite,
    "machines": cmd_machines,
    "check-evidence-ready": cmd_check_evidence_ready,
    "lock-acquire": cmd_lock_acquire,
    "lock-record-pids": cmd_lock_record_pids,
    "lock-release": cmd_lock_release,
    "auth-refresh": cmd_auth_refresh,
    "guard": cmd_guard,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return DISPATCH[args.command](args)
    except (KeyError, ValueError, FileNotFoundError, PermissionError, TrackerError, HerdrError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
