"""Remote verify offloading (`factory-kit verify --machine <id>`)."""

from __future__ import annotations

import json
import posixpath
import secrets
import shlex
import time
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import (
    HerdrError,
    exec_remote,
    get_terminal,
    job_terminal_name,
    kill_terminal,
    read_agent_output,
    read_remote_file,
    remote_path_exists,
    spawn_worker_terminal,
    wait_terminal,
    write_remote_file,
)
from factory_kit.config import load_repo_policy, resolve_project_slug, utc_now_iso
from factory_kit.ingest import RepoBoardStore, atomic_write_text
from factory_kit.remote.git_sync import _warm_worktree_for_slot, sync_worktree_to_remote
from factory_kit.remote.machines import RemoteExecutionError, _pkg_attr, check_remote_machine
from factory_kit.verify_queue import acquire_verify_slot


def _build_remote_fallback_verify_script(
    *,
    remote_wt: str,
    remote_stage: str,
    head_sha: str,
    commands: list[str],
) -> str:
    log_path = posixpath.join(remote_stage, "verify.log")
    md_path = posixpath.join(remote_stage, "verify.md")
    summary_path = posixpath.join(remote_stage, "verify-summary.json")
    done_path = posixpath.join(remote_stage, "verify.done")

    cmd_blocks: list[str] = []
    for raw_cmd in commands:
        quoted_label = shlex.quote(raw_cmd)
        cmd_blocks.append(
            f'echo "=== RUN: "{quoted_label}" ===" >> {shlex.quote(log_path)}\n'
            f"if ! ({raw_cmd}) >> {shlex.quote(log_path)} 2>&1; then\n"
            f'  STATUS="FAIL"\n'
            f'  ERRORS="$ERRORS\\nCommand failed: "{quoted_label}\n'
            "fi\n"
        )
    if not cmd_blocks:
        cmd_blocks.append(f'echo "No verify commands configured; passing." >> {shlex.quote(log_path)}\n')

    return (
        "#!/bin/sh\n"
        "set -u\n"
        f"cd {shlex.quote(remote_wt)} || exit 1\n"
        f"mkdir -p {shlex.quote(remote_stage)}\n"
        f": > {shlex.quote(log_path)}\n"
        'START_TS=$(date +%s)\n'
        'STATUS="PASS"\n'
        'ERRORS=""\n'
        + "\n".join(cmd_blocks)
        + 'END_TS=$(date +%s)\n'
        + 'ELAPSED=$((END_TS - START_TS))\n'
        + f'cat > {shlex.quote(md_path)} <<EOF_MD\n'
        + 'VERDICT: $STATUS\n\n'
        + f'Verified commit `{head_sha}` remotely in ${{ELAPSED}}s.\n'
        + '$ERRORS\n'
        + 'EOF_MD\n'
        + "python3 -c 'import json,sys; open(sys.argv[1],\"w\").write(json.dumps({\"status\":sys.argv[2],\"head_sha\":sys.argv[3],\"regressions\":[],\"known_failures\":0,\"pre_existing_unlisted\":[],\"errors\":[] if sys.argv[2]==\"PASS\" else [\"Remote verify failed\"],\"duration_seconds\":int(sys.argv[4])}, indent=2)+\"\\n\")' "
        + f'{shlex.quote(summary_path)} "$STATUS" {shlex.quote(head_sha)} "$ELAPSED"\n'
        + f'echo "$STATUS" > {shlex.quote(done_path)}\n'
        + '[ "$STATUS" = "PASS" ]\n'
    )


def _extract_fallback_commands(policy: dict[str, Any], pytest_workers: str | None, vitest_workers: str | None) -> list[str]:
    verify_cfg = policy.get("verify") or {}
    kind = str(verify_cfg.get("kind") or "generic")
    if kind == "generic":
        return [str(c).strip() for c in (verify_cfg.get("commands") or []) if str(c).strip()]
    if kind == "dotnet":
        cmds: list[str] = []
        solution = str(verify_cfg.get("solution") or "").strip()
        if solution:
            cmds.append(f"dotnet test {shlex.quote(solution)} --nologo")
        else:
            cmds.append("dotnet test --nologo")
        for fc in verify_cfg.get("frontend_commands") or []:
            if str(fc).strip():
                cmds.append(str(fc).strip())
        return cmds
    if kind == "node-ts":
        cmds = []
        vw = f"--maxWorkers={shlex.quote(str(vitest_workers))}" if vitest_workers else ""
        for item in verify_cfg.get("components") or []:
            if isinstance(item, dict):
                cdir = str(item.get("dir") or item.get("name") or "").strip().strip("/")
                if cdir:
                    cmds.append(f"cd {shlex.quote(cdir)} && npx vitest run {vw}".strip())
        return cmds
    if kind == "python-ts":
        cmds = []
        pw = f"-n {shlex.quote(str(pytest_workers))}" if pytest_workers else ""
        cmds.append(f"cd backend && if [ -x .venv/bin/pytest ]; then .venv/bin/pytest {pw}; else pytest {pw}; fi".strip())
        vw = f"--maxWorkers={shlex.quote(str(vitest_workers))}" if vitest_workers else ""
        cmds.append(f"cd frontend && npm test -- --run {vw}".strip())
        return cmds
    return []


def run_remote_verify(
    root: Path,
    job_id: str,
    worktree: Path,
    machine_id: str,
    *,
    base_override: str | None = None,
    no_baseline: bool = False,
    components_override: list[str] | None = None,
    pytest_workers: str | None = None,
    vitest_workers: str | None = None,
    timeout: int | None = None,
    no_queue: bool = False,
    keep_pane: bool = False,
    project_slug: str | None = None,
    on_queue_wait: Any | None = None,
    scope: str | None = None,
    standalone_out: Path | None = None,
) -> dict[str, Any]:
    """Run verification for a job (or standalone suite) on a remote machine via `hc --on <machine>`."""
    from factory_kit.workflow import sync_repo_to_db

    run_remote = _pkg_attr("exec_remote", exec_remote)
    write_file = _pkg_attr("write_remote_file", write_remote_file)
    read_file = _pkg_attr("read_remote_file", read_remote_file)
    read_out = _pkg_attr("read_agent_output", read_agent_output)
    spawn_term = _pkg_attr("spawn_worker_terminal", spawn_worker_terminal)
    wait_term = _pkg_attr("wait_terminal", wait_terminal)
    get_term = _pkg_attr("get_terminal", get_terminal)
    path_exists = _pkg_attr("remote_path_exists", remote_path_exists)
    kill_term = _pkg_attr("kill_terminal", kill_terminal)
    check_machine = _pkg_attr("check_remote_machine", check_remote_machine)
    sync_wt = _pkg_attr("sync_worktree_to_remote", sync_worktree_to_remote)

    resolved_root = root.expanduser().resolve()
    wt = worktree.expanduser().resolve()
    slug = project_slug or resolve_project_slug(resolved_root)
    store = RepoBoardStore(resolved_root, project_slug=slug)
    if standalone_out is None:
        store.get_job(job_id)

    m_check = check_machine(resolved_root, machine_id)
    if not m_check["online"]:
        raise RemoteExecutionError(m_check.get("error") or f"Remote machine '{machine_id}' is offline")

    policy = load_repo_policy(resolved_root)
    verify_cfg = policy.get("verify") or {}
    base = base_override or policy["base_branch"]
    eff_timeout = int(timeout or verify_cfg.get("timeout") or 1200)
    eff_pytest = pytest_workers if pytest_workers is not None else m_check.get("pytest_workers")
    eff_vitest = vitest_workers if vitest_workers is not None else m_check.get("vitest_workers")
    eff_scope = str(scope or verify_cfg.get("scope") or "").strip().lower() or None

    hc_machine = m_check["hc_machine"]
    remote_root = m_check["root_path"]
    fk_bin = m_check["factory_kit_bin"]

    job_dir = standalone_out.expanduser().resolve() if standalone_out is not None else (store.factory_dir / "jobs" / job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    local_verify_md = job_dir / "verify.md"
    local_verify_log = job_dir / "verify.log"

    def _run_body(slot_index: int | None = None) -> dict[str, Any]:
        started = time.monotonic()
        sync_info = sync_wt(
            m_check,
            wt,
            base,
            worktree_rel=_warm_worktree_for_slot(m_check["warm_worktree"], slot_index),
            sync_known_failures=store.factory_dir / "known-failures.txt",
        )
        remote_wt = sync_info["remote_worktree"]
        head_sha = sync_info["head_sha"]
        eff_remote_base = sync_info.get("base_sha") or base

        token = secrets.token_hex(5)
        remote_stage = f"/tmp/fk-verify-{slug}-{job_id}-{token}"
        remote_done = posixpath.join(remote_stage, "verify.done")
        remote_md = posixpath.join(remote_stage, "verify.md")
        remote_log = posixpath.join(remote_stage, "verify.log")
        remote_summary = posixpath.join(remote_stage, "verify-summary.json")

        # Detect whether `factory-kit` is installed on the remote machine
        fk_probe = run_remote(
            hc_machine,
            ["sh", "-c", f"command -v {shlex.quote(fk_bin)} >/dev/null 2>&1"],
            timeout=15.0,
        )
        use_remote_fk = bool(fk_probe["ok"])

        if use_remote_fk:
            fk_cmd = [
                fk_bin,
                "--root",
                remote_root,
                "verify",
                job_id,
                "--worktree",
                remote_wt,
                "--standalone-out",
                remote_stage,
                "--no-queue",
                "--local",
                "--uncapped-workers",
                "--base",
                eff_remote_base,
                "--timeout",
                str(eff_timeout),
            ]
            if no_baseline:
                fk_cmd.append("--no-baseline")
            if eff_scope:
                fk_cmd.extend(["--scope", eff_scope])
            if components_override:
                fk_cmd.extend(["--components", ",".join(components_override)])
            if eff_pytest is not None:
                fk_cmd.extend(["--pytest-workers", str(eff_pytest)])
            if eff_vitest is not None:
                fk_cmd.extend(["--vitest-workers", str(eff_vitest)])
            runner_sh = (
                "#!/bin/sh\n"
                f"mkdir -p {shlex.quote(remote_stage)}\n"
                f"{' '.join(shlex.quote(a) for a in fk_cmd)}\n"
                "RC=$?\n"
                f'echo "$RC" > {shlex.quote(remote_done)}\n'
                "exit $RC\n"
            )
        else:
            fallback_cmds = _extract_fallback_commands(policy, eff_pytest, eff_vitest)
            runner_sh = _build_remote_fallback_verify_script(
                remote_wt=remote_wt,
                remote_stage=remote_stage,
                head_sha=head_sha,
                commands=fallback_cmds,
            )

        remote_script = posixpath.join(remote_stage, "run-verify.sh")
        write_file(hc_machine, remote_script, runner_sh, timeout=20.0)

        term_name = job_terminal_name("fkv", job_id, token)
        terminal_addr: str | None = None
        timed_out = False

        try:
            spawned = spawn_term(
                name=term_name,
                cwd=remote_root,
                argv=["sh", remote_script],
                machine=hc_machine,
                labels={
                    "factory_project": slug,
                    "factory_job": job_id,
                    "factory_stage": "verify",
                    "factory_machine": machine_id,
                },
                show_tab=False,
            )
            terminal_addr = str(spawned["address"])

            deadline = time.monotonic() + eff_timeout + 60.0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                wait_res = wait_term(terminal_addr, timeout=min(60.0, max(5.0, remaining)))
                try:
                    info = get_term(terminal_addr, timeout=5.0)
                    t_state = str(info.get("state") or wait_res.get("state") or "live").lower()
                except HerdrError:
                    t_state = str(wait_res.get("state") or "live").lower()

                if t_state == "finished" or path_exists(hc_machine, remote_done, timeout=10.0):
                    break

            elapsed = max(0, int(round(time.monotonic() - started)))

            # Pull verify.md, verify.log, and verify-summary.json back to local JOB/
            pulled_md = ""
            try:
                pulled_md = read_file(hc_machine, remote_md, timeout=30.0)
            except HerdrError:
                pulled_md = ""

            pulled_log = ""
            try:
                pulled_log = read_file(hc_machine, remote_log, timeout=45.0)
            except HerdrError:
                if terminal_addr:
                    try:
                        pulled_log = str(read_out(terminal_addr, lines=400).get("text") or "")
                    except HerdrError:
                        pulled_log = ""

            if pulled_log:
                atomic_write_text(local_verify_log, pulled_log)

            summary: dict[str, Any] = {
                "status": "FAIL" if timed_out else "PASS",
                "head_sha": head_sha,
                "regressions": [],
                "known_failures": 0,
                "pre_existing_unlisted": [],
                "errors": [f"Remote verify on '{machine_id}' timed out after {eff_timeout}s"] if timed_out else [],
                "duration_seconds": elapsed,
                "machine": machine_id,
                "remote_runner": "factory-kit" if use_remote_fk else "shell-fallback",
            }
            try:
                raw_sum = read_file(hc_machine, remote_summary, timeout=20.0)
                parsed_sum = json.loads(raw_sum)
                if isinstance(parsed_sum, dict):
                    summary.update(parsed_sum)
                    summary["machine"] = machine_id
                    summary["remote_runner"] = "factory-kit" if use_remote_fk else "shell-fallback"
                    if timed_out:
                        summary["status"] = "FAIL"
                        summary.setdefault("errors", []).append(f"Remote verify timed out after {eff_timeout}s")
            except (HerdrError, json.JSONDecodeError):
                if pulled_md:
                    first = pulled_md.strip().splitlines()[0].upper() if pulled_md.strip() else ""
                    summary["status"] = "PASS" if ("VERDICT: PASS" in first and not timed_out) else "FAIL"
                else:
                    summary["status"] = "FAIL"
                    if not summary["errors"]:
                        summary["errors"] = [f"Remote verify on '{machine_id}' did not produce verify.md"]

            if pulled_md:
                atomic_write_text(local_verify_md, pulled_md)
            else:
                err_lines = "\n".join(f"- {e}" for e in summary.get("errors") or [])
                atomic_write_text(
                    local_verify_md,
                    f"VERDICT: {summary['status']}\n\nRemote verify on `{machine_id}` (`{head_sha}`) in {elapsed}s.\n\n{err_lines}\n",
                )

            if standalone_out is not None:
                atomic_write_text(job_dir / "verify-summary.json", json.dumps(summary, indent=2) + "\n")
            else:
                store.update_job(job_id, lambda j: {**j, "verify": summary, "updated": utc_now_iso()})
                store.emit_event(job_id, "verify.completed", summary)
                sync_repo_to_db(resolved_root)

            return {
                "job_id": job_id,
                **summary,
                "verify_file": str(local_verify_md),
                "verify_log": str(local_verify_log),
            }
        finally:
            if terminal_addr and not keep_pane:
                kill_term(terminal_addr, remove=True, best_effort=True)
            run_remote(hc_machine, ["rm", "-rf", remote_stage], timeout=15.0)

    if no_queue:
        return _run_body(None)

    with acquire_verify_slot(
        slug,
        job_id,
        wt,
        machine=machine_id,
        max_concurrent=m_check["verify_max_concurrent"],
        on_wait=on_queue_wait,
    ) as slot_index:
        return _run_body(slot_index)
