"""Herdr (`hc`) worker execution loop for local and remote factory roles."""

from __future__ import annotations

import posixpath
import secrets
import time
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import (
    HerdrError,
    exec_remote,
    get_terminal,
    job_terminal_name,
    kill_terminal,
    notify,
    read_agent_output,
    read_remote_file,
    remote_path_exists,
    send_terminal_text,
    spawn_worker_terminal,
    wait_terminal,
    write_remote_file,
)
from factory_kit.config import get_dispatch_config, load_repo_policy, utc_now_iso
from factory_kit.dispatch.brief import _stage_remote_job_context, render_dispatch_brief
from factory_kit.dispatch.routing import (
    REVIEW_ROLES,
    _file_sha256,
    _git_head_sha,
    _store_for_root,
    _sync_db_best_effort,
    normalize_role,
    plan_route,
    target_output_path,
    validate_role_output,
)
from factory_kit.dispatch.slots import acquire_dispatch_slot
from factory_kit.ingest import atomic_write_text
from factory_kit.remote import (
    pull_builder_commits_from_remote,
    resolve_remote_machine,
    sync_worktree_to_remote,
)


def _record_dispatch_history(
    root: Path,
    job_id: str,
    entry: dict[str, Any],
    *,
    event_name: str,
) -> None:
    store = _store_for_root(root)
    try:
        def _mut(job: dict[str, Any]) -> dict[str, Any]:
            rt = dict(job.get("runtime") or {}) if isinstance(job.get("runtime"), dict) else {}
            dispatches = list(rt.get("dispatches") or [])
            dispatches.append(entry)
            rt["dispatches"] = dispatches[-30:]
            rt["updated_at"] = utc_now_iso()
            job["runtime"] = rt
            job["updated"] = utc_now_iso()
            return job

        store.update_job(job_id, _mut)
        store.emit_event(job_id, event_name, entry, runtime=str(entry.get("runtime") or "herdr"))
        _sync_db_best_effort(root)
    except KeyError:
        pass


def _save_terminal_log(target: str, log_path: Path) -> str | None:
    try:
        res = read_agent_output(target, lines=250)
        text = str(res.get("text") or "")
        if text:
            atomic_write_text(log_path, text)
            return str(log_path)
    except HerdrError:
        pass
    return None


def _build_worker_command(
    *,
    kind: str,
    argv: list[str],
    cwd: Path | str,
    root_path: Path | str,
    job_dir: Path | str,
    trigger_prompt: str,
    eff_timeout: int,
) -> tuple[list[str], bool]:
    """Build the final worker command and return `(effective_argv, is_one_shot)`.

    For Antigravity CLI (`kind == "agy"`), `herdr-core` (`hc`) does not yet detect `agy`'s
    TUI idle/working state, so Factory Kit runs `agy` non-interactively via `-p` inside `hc`
    with `--add-dir` access to the job folder and structured JSON output for usage tracking.
    """
    cmd = list(argv)
    if kind != "agy":
        return cmd, False

    if (
        "--mode" not in cmd
        and not any(a.startswith("--mode=") for a in cmd)
        and "--dangerously-skip-permissions" not in cmd
    ):
        cmd.extend(["--mode", "auto"])

    existing_add_dirs: set[str] = set()
    for idx, tok in enumerate(cmd):
        if tok == "--add-dir" and idx + 1 < len(cmd):
            existing_add_dirs.add(str(cmd[idx + 1]))
        elif tok.startswith("--add-dir="):
            existing_add_dirs.add(tok.split("=", 1)[1])

    cwd_str = str(cwd)
    for extra_dir in (str(job_dir), str(root_path)):
        if extra_dir and extra_dir != cwd_str and extra_dir not in existing_add_dirs:
            cmd.extend(["--add-dir", extra_dir])
            existing_add_dirs.add(extra_dir)

    has_print = any(
        tok in ("-p", "--print", "--prompt") or tok.startswith(("--print=", "--prompt="))
        for tok in cmd
    )
    if not has_print:
        cmd.extend(["-p", trigger_prompt])

    has_timeout = any(tok == "--print-timeout" or tok.startswith("--print-timeout=") for tok in cmd)
    if not has_timeout:
        cmd.extend(["--print-timeout", f"{max(30, int(eff_timeout))}s"])

    has_out_fmt = any(tok == "--output-format" or tok.startswith("--output-format=") for tok in cmd)
    if not has_out_fmt:
        cmd.extend(["--output-format", "json"])

    return cmd, True


def _wait_worker_boot(
    terminal_addr: str,
    *,
    startup_timeout: int,
    project_name: str,
    job_id: str,
    norm_role: str,
    runtime_id: str,
) -> bool:
    """Wait for an interactive CLI worker to finish booting; returns blocked_notified flag."""
    blocked_notified = False
    ready_deadline = time.monotonic() + startup_timeout
    wait_terminal(terminal_addr, timeout=min(15.0, float(startup_timeout)))
    while time.monotonic() < ready_deadline:
        try:
            info = get_terminal(terminal_addr, timeout=4.0)
        except HerdrError:
            time.sleep(1.0)
            continue
        st = info.get("status") or ""
        if info.get("state") == "finished":
            raise RuntimeError(f"Worker terminal '{terminal_addr}' exited immediately during startup")
        if st in ("idle", "done", ""):
            break
        if st == "blocked" and not blocked_notified:
            blocked_notified = True
            notify(
                f"Factory worker blocked ({project_name})",
                f"{job_id} · {norm_role} ({runtime_id}) needs approval in Herdr ({terminal_addr})",
                sound="request",
            )
        wait_terminal(terminal_addr, timeout=min(15.0, max(5.0, ready_deadline - time.monotonic())))
    return blocked_notified


def _check_remote_completion(
    *,
    hc_machine: str,
    remote_sentinel_path: str,
    remote_target_output: str,
    target_output: Path,
    norm_role: str,
    prev_output_sha: str | None,
    t_status: str,
    t_state: str,
    remote_machine_info: dict[str, Any] | None,
    remote_wt: str | None,
    wt_path: Path,
    prev_head_sha: str | None,
) -> tuple[bool, int | None, str]:
    sentinel_done = remote_path_exists(hc_machine, remote_sentinel_path, timeout=10.0)
    should_pull = sentinel_done or t_status in ("idle", "done") or t_state == "finished"
    output_valid = False
    valid_detail = f"Waiting for remote {target_output.name}"
    if should_pull and remote_path_exists(hc_machine, remote_target_output, timeout=10.0):
        try:
            remote_content = read_remote_file(hc_machine, remote_target_output, timeout=30.0)
            target_output.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target_output, remote_content)
            output_valid, valid_detail = validate_role_output(norm_role, target_output)
        except HerdrError as exc:
            valid_detail = str(exc)

    cur_sha = _file_sha256(target_output)
    output_updated = bool(
        output_valid and cur_sha is not None and (prev_output_sha is None or cur_sha != prev_output_sha)
    )
    if (sentinel_done and output_valid) or (
        output_updated and (t_status in ("idle", "done") or t_state == "finished")
    ):
        if norm_role == "builder" and remote_machine_info and remote_wt and prev_head_sha:
            pull_res = pull_builder_commits_from_remote(
                remote_machine_info,
                remote_wt,
                wt_path,
                prev_head_sha,
            )
            pulled = int(pull_res["commits_pulled"])
            if pulled > 0 or sentinel_done:
                return True, pulled, valid_detail
            return False, pulled, valid_detail
        return True, None, valid_detail
    return False, None, valid_detail


def _check_local_completion(
    *,
    sentinel_path: Path,
    target_output: Path,
    norm_role: str,
    prev_output_sha: str | None,
    t_status: str,
    t_state: str,
    wt_path: Path,
    prev_head_sha: str | None,
) -> tuple[bool, str]:
    sentinel_done = sentinel_path.exists()
    cur_sha = _file_sha256(target_output)
    output_valid, valid_detail = validate_role_output(norm_role, target_output)
    output_updated = bool(
        output_valid and cur_sha is not None and (prev_output_sha is None or cur_sha != prev_output_sha)
    )
    if sentinel_done and output_valid:
        return True, valid_detail
    if output_updated and (t_status in ("idle", "done") or t_state == "finished"):
        if norm_role == "builder":
            new_head = _git_head_sha(wt_path)
            if prev_head_sha is None or new_head != prev_head_sha:
                return True, valid_detail
        else:
            return True, valid_detail
    return False, valid_detail


def dispatch_role(
    root: Path,
    job_id: str,
    *,
    role: str,
    round_num: int | None = None,
    worktree: Path | None = None,
    profile: str | None = None,
    route_overrides: dict[str, str] | None = None,
    picked_reviewers: list[str] | None = None,
    extra_note: str | None = None,
    timeout_s: int | None = None,
    keep_pane: bool | None = None,
    show_tab: bool | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Dispatch a single factory role to a Herdr (`hc`) worker terminal and wait for completion."""
    resolved_root = root.expanduser().resolve()
    norm_role = normalize_role(role)
    store = _store_for_root(resolved_root)
    job = store.get_job(job_id)

    plan = plan_route(
        resolved_root,
        job_id,
        profile=profile,
        route_overrides=route_overrides,
        save=False,
    )
    role_plan = plan["roles"][norm_role]
    if role_plan["mode"] == "inline":
        return {
            "ok": True,
            "mode": "inline",
            "job_id": job_id,
            "role": norm_role,
            "runtime": "inline",
            "profile": plan["profile"],
            "message": f"Role '{norm_role}' is routed to inline; run with native subagent.",
        }

    if not plan["ready"]:
        raise RuntimeError("Routing preflight failed: " + "; ".join(plan["errors"]))

    eff_round = int(round_num if round_num is not None else (job.get("round") or (0 if norm_role == "spec_writer" else 1)))
    if norm_role != "spec_writer" and eff_round < 1:
        eff_round = 1

    wt_path = (
        worktree.expanduser().resolve()
        if worktree
        else (resolved_root / str(job.get("worktree") or f".worktrees/{job_id}")).resolve()
    )
    cwd = resolved_root if norm_role == "spec_writer" else wt_path
    if norm_role != "spec_writer" and not cwd.exists():
        raise FileNotFoundError(f"Worktree does not exist for role '{norm_role}': {cwd}")

    job_dir = resolved_root / "factory" / "jobs" / job_id
    target_output = target_output_path(job_dir, norm_role, eff_round)
    dispatches_dir = job_dir / "dispatches"
    dispatches_dir.mkdir(parents=True, exist_ok=True)
    sentinel_path = dispatches_dir / f"r{eff_round}-{norm_role}.done"
    log_path = dispatches_dir / f"r{eff_round}-{norm_role}.log"

    dispatch_cfg = get_dispatch_config()
    eff_timeout = int(
        timeout_s
        or role_plan.get("timeout_s")
        or dispatch_cfg.get("default_timeout_s")
        or 1200
    )
    startup_timeout = max(10, int(dispatch_cfg.get("startup_timeout_s") or 60))
    close_pane = (
        (not keep_pane)
        if keep_pane is not None
        else bool(dispatch_cfg.get("close_pane_on_done", True))
    )
    eff_show_tab = bool(show_tab if show_tab is not None else dispatch_cfg.get("show_tab", False))

    runtime_id = str(role_plan["runtime"])
    argv = list(role_plan["argv"])
    machine = str(role_plan.get("machine") or "") or None
    slug_safe = job_terminal_name("fk", job_id, f"{norm_role}-r{eff_round}")

    remote_machine_info: dict[str, Any] | None = None
    hc_machine: str | None = None
    remote_stage: str | None = None
    remote_job_dir: str | None = None
    remote_brief_path: str | None = None
    remote_target_output: str | None = None
    remote_sentinel_path: str | None = None
    remote_wt: str | None = None
    remote_paths_map: dict[str, str] | None = None

    if machine:
        remote_machine_info = resolve_remote_machine(resolved_root, machine)
        hc_machine = remote_machine_info["hc_machine"]
        tok = secrets.token_hex(5)
        remote_stage = f"/tmp/fk-dispatch-{store.project_name}-{job_id}-r{eff_round}-{norm_role}-{tok}"
        remote_job_dir = posixpath.join(remote_stage, "job")
        rel_out = target_output.relative_to(job_dir).as_posix()
        remote_target_output = posixpath.join(remote_job_dir, rel_out)
        remote_sentinel_path = posixpath.join(remote_stage, f"r{eff_round}-{norm_role}.done")
        remote_brief_path = posixpath.join(remote_stage, f"r{eff_round}-{norm_role}.brief.md")
        wt_rel = f".worktrees/fk-dispatch-{job_id}" if norm_role == "builder" else remote_machine_info["warm_worktree"]
        remote_wt = (
            wt_rel
            if wt_rel.startswith("/")
            else posixpath.normpath(posixpath.join(remote_machine_info["root_path"], wt_rel))
        )
        remote_paths_map = {
            "root": remote_machine_info["root_path"],
            "job_dir": remote_job_dir,
            "worktree": remote_wt,
            "target_output": remote_target_output,
            "sentinel_path": remote_sentinel_path,
        }

    brief_path = render_dispatch_brief(
        root=resolved_root,
        job_id=job_id,
        job=job,
        role=norm_role,
        round_num=eff_round,
        worktree=wt_path if norm_role != "spec_writer" else None,
        target_output=target_output,
        sentinel_path=sentinel_path,
        picked_reviewers=picked_reviewers,
        extra_note=extra_note,
        remote_paths=remote_paths_map,
    )

    trigger_brief = remote_brief_path or str(brief_path)
    trigger_out = remote_target_output or str(target_output)
    trigger_sentinel = remote_sentinel_path or str(sentinel_path)
    trigger_prompt = (
        f"Read and execute {trigger_brief}. "
        f"Write the deliverable to {trigger_out} and write DONE to {trigger_sentinel} when finished."
    )

    eff_cwd_str = str(remote_wt if machine else cwd)
    eff_root_str = str(remote_paths_map["root"] if remote_paths_map else resolved_root)
    eff_job_dir_str = str(remote_paths_map["job_dir"] if remote_paths_map else job_dir)
    worker_argv, is_one_shot = _build_worker_command(
        kind=str(role_plan["kind"]),
        argv=argv,
        cwd=eff_cwd_str,
        root_path=eff_root_str,
        job_dir=eff_job_dir_str,
        trigger_prompt=trigger_prompt,
        eff_timeout=eff_timeout,
    )

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "mode": "herdr",
            "job_id": job_id,
            "role": norm_role,
            "round": eff_round,
            "profile": plan["profile"],
            "runtime": runtime_id,
            "kind": role_plan["kind"],
            "one_shot": is_one_shot,
            "machine": machine,
            "argv": worker_argv,
            "cwd": eff_cwd_str,
            "terminal_name": slug_safe,
            "brief_path": str(brief_path),
            "remote_brief_path": remote_brief_path,
            "target_output": str(target_output),
            "sentinel_path": str(sentinel_path),
            "trigger_prompt": trigger_prompt,
            "close_pane_on_done": close_pane,
            "timeout_s": eff_timeout,
        }

    prev_output_sha = _file_sha256(target_output)
    prev_head_sha = _git_head_sha(wt_path) if norm_role == "builder" else None
    if sentinel_path.exists():
        try:
            sentinel_path.unlink()
        except OSError:
            pass

    started_at = utc_now_iso()
    started_mono = time.monotonic()
    terminal_addr: str | None = None
    final_status = "failed"
    final_error: str | None = None
    blocked_notified = False
    slot_used: int | None = None
    commits_pulled: int | None = None
    agy_raw_output = ""

    with acquire_dispatch_slot(store.project_name, job_id, norm_role, runtime_id, machine=machine) as slot:
        slot_used = slot
        try:
            spawn_cwd: Path | str = cwd
            if machine and remote_machine_info and hc_machine and remote_stage and remote_job_dir and remote_brief_path:
                policy = load_repo_policy(resolved_root)
                base_ref = policy["base_branch"]
                sync_src = resolved_root if norm_role == "spec_writer" else wt_path
                wt_rel = (
                    f".worktrees/fk-dispatch-{job_id}"
                    if norm_role == "builder"
                    else remote_machine_info["warm_worktree"]
                )
                branch_for_sync = str(job.get("branch") or f"factory/{job_id}") if norm_role == "builder" else None
                sync_res = sync_worktree_to_remote(
                    remote_machine_info,
                    sync_src,
                    base_ref,
                    worktree_rel=wt_rel,
                    branch_name=branch_for_sync,
                )
                remote_wt = sync_res["remote_worktree"]
                spawn_cwd = remote_wt
                _stage_remote_job_context(hc_machine, job_dir, remote_job_dir)
                write_remote_file(hc_machine, remote_brief_path, brief_path.read_text(encoding="utf-8"))

            labels = {
                "factory_project": store.project_name,
                "factory_job": job_id,
                "factory_role": norm_role,
                "factory_runtime": runtime_id,
                "factory_round": f"R{eff_round}",
            }
            if machine:
                labels["factory_machine"] = machine
            spawned = spawn_worker_terminal(
                name=slug_safe,
                cwd=spawn_cwd,
                argv=worker_argv,
                machine=hc_machine,
                labels=labels,
                show_tab=eff_show_tab,
            )
            terminal_addr = str(spawned["address"])

            if not is_one_shot:
                blocked_notified = _wait_worker_boot(
                    terminal_addr,
                    startup_timeout=startup_timeout,
                    project_name=store.project_name,
                    job_id=job_id,
                    norm_role=norm_role,
                    runtime_id=runtime_id,
                )
                send_terminal_text(terminal_addr, trigger_prompt)

            deadline = time.monotonic() + eff_timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    final_status = "timeout"
                    final_error = f"Worker '{runtime_id}' timed out after {eff_timeout}s without completing {target_output.name}"
                    break

                wait_chunk = min(45.0, max(5.0, remaining))
                wait_res = wait_terminal(terminal_addr, timeout=wait_chunk)

                try:
                    info = get_terminal(terminal_addr, timeout=4.0)
                    t_state = str(info.get("state") or wait_res.get("state") or "live").lower()
                    t_status = str(info.get("status") or wait_res.get("status") or "").lower()
                except HerdrError:
                    t_state = str(wait_res.get("state") or "live").lower()
                    t_status = str(wait_res.get("status") or "").lower()

                if machine and hc_machine and remote_sentinel_path and remote_target_output:
                    done, pulled, valid_detail = _check_remote_completion(
                        hc_machine=hc_machine,
                        remote_sentinel_path=remote_sentinel_path,
                        remote_target_output=remote_target_output,
                        target_output=target_output,
                        norm_role=norm_role,
                        prev_output_sha=prev_output_sha,
                        t_status=t_status,
                        t_state=t_state,
                        remote_machine_info=remote_machine_info,
                        remote_wt=remote_wt,
                        wt_path=wt_path,
                        prev_head_sha=prev_head_sha,
                    )
                    if pulled is not None:
                        commits_pulled = pulled
                    if done:
                        final_status = "completed"
                        break
                else:
                    done, valid_detail = _check_local_completion(
                        sentinel_path=sentinel_path,
                        target_output=target_output,
                        norm_role=norm_role,
                        prev_output_sha=prev_output_sha,
                        t_status=t_status,
                        t_state=t_state,
                        wt_path=wt_path,
                        prev_head_sha=prev_head_sha,
                    )
                    if done:
                        final_status = "completed"
                        break

                if t_status == "blocked":
                    if not blocked_notified:
                        blocked_notified = True
                        notify(
                            f"Factory worker blocked ({store.project_name})",
                            f"{job_id} · {norm_role} ({runtime_id}) waiting for input in Herdr ({terminal_addr})",
                            sound="request",
                        )
                        store.emit_event(
                            job_id,
                            "dispatch.blocked",
                            {
                                "role": norm_role,
                                "round": eff_round,
                                "runtime": runtime_id,
                                "machine": machine,
                                "pane_id": terminal_addr,
                            },
                            runtime=runtime_id,
                        )
                    time.sleep(min(5.0, max(1.0, deadline - time.monotonic())))
                    continue
                blocked_notified = False

                if t_status == "error":
                    final_status = "error"
                    final_error = f"Worker '{runtime_id}' reported status=error in Herdr ({terminal_addr})"
                    break

                if t_state == "finished":
                    final_status = "failed"
                    final_error = (
                        f"Worker '{runtime_id}' exited before satisfying output contract ({valid_detail})"
                    )
                    break

        except Exception as exc:
            final_status = "failed"
            final_error = str(exc)
        finally:
            saved_log: str | None = None
            if terminal_addr:
                if role_plan["kind"] == "agy" and final_status == "completed":
                    try:
                        agy_raw_output = str(read_agent_output(terminal_addr, lines=250).get("text") or "")
                    except HerdrError:
                        agy_raw_output = ""
                if final_status != "completed":
                    saved_log = _save_terminal_log(terminal_addr, log_path)
                if close_pane:
                    kill_terminal(terminal_addr, remove=True, best_effort=True)
            if machine and hc_machine and remote_stage:
                exec_remote(hc_machine, ["rm", "-rf", remote_stage], timeout=15.0)

    duration_s = max(0, int(round(time.monotonic() - started_mono)))
    finished_at = utc_now_iso()

    usage_summary: dict[str, Any] | None = None
    if role_plan["kind"] == "agy" and agy_raw_output:
        try:
            from factory_kit.token_usage.store import record_agy_dispatch_usage

            usage_payload = record_agy_dispatch_usage(
                resolved_root,
                job_id,
                role=norm_role,
                round_num=eff_round,
                agy_output_text=agy_raw_output,
                argv=worker_argv,
                started_at=started_at,
                finished_at=finished_at,
            )
            if usage_payload and usage_payload.get("summary", {}).get("total_tokens", 0) > 0:
                usage_summary = {
                    "total_tokens": usage_payload["summary"]["total_tokens"],
                    "estimated_cost_usd": usage_payload["summary"]["estimated_cost_usd"],
                    "models": usage_payload["summary"]["models"],
                }
        except Exception:
            pass
    elif not machine and role_plan["kind"] in ("claude", "codex", "pi"):
        try:
            from factory_kit.token_usage.store import collect_for_dispatch

            usage_payload = collect_for_dispatch(
                resolved_root,
                job_id,
                runtime_kind=str(role_plan["kind"]),
                role=norm_role,
                round_num=eff_round,
                cwd=cwd,
                started_at=started_at,
                finished_at=finished_at,
            )
            if usage_payload.get("summary", {}).get("total_tokens", 0) > 0:
                usage_summary = {
                    "total_tokens": usage_payload["summary"]["total_tokens"],
                    "estimated_cost_usd": usage_payload["summary"]["estimated_cost_usd"],
                    "models": usage_payload["summary"]["models"],
                }
        except Exception:
            pass
    elif machine and remote_machine_info and role_plan["kind"] in ("claude", "codex", "pi"):
        try:
            from factory_kit.token_usage.remote_collect import collect_remote_dispatch_usage

            usage_payload = collect_remote_dispatch_usage(
                resolved_root,
                job_id,
                machine_info=remote_machine_info,
                runtime_kind=str(role_plan["kind"]),
                role=norm_role,
                round_num=eff_round,
                remote_cwd=eff_cwd_str,
                started_at=started_at,
                finished_at=finished_at,
            )
            if usage_payload and usage_payload.get("summary", {}).get("total_tokens", 0) > 0:
                usage_summary = {
                    "total_tokens": usage_payload["summary"]["total_tokens"],
                    "estimated_cost_usd": usage_payload["summary"]["estimated_cost_usd"],
                    "models": usage_payload["summary"]["models"],
                }
        except Exception:
            pass

    entry: dict[str, Any] = {
        "role": norm_role,
        "round": eff_round,
        "runtime": runtime_id,
        "kind": role_plan["kind"],
        "machine": machine,
        "profile": plan["profile"],
        "status": final_status,
        "pane_id": terminal_addr,
        "pane_closed": bool(close_pane and terminal_addr),
        "slot": slot_used,
        "duration_s": duration_s,
        "started_at": started_at,
        "finished_at": finished_at,
        "output_path": str(target_output),
    }
    if usage_summary is not None:
        entry["usage"] = usage_summary
    if commits_pulled is not None:
        entry["commits_pulled"] = commits_pulled
    if final_error:
        entry["error"] = final_error

    _record_dispatch_history(
        resolved_root,
        job_id,
        entry,
        event_name="dispatch.completed" if final_status == "completed" else "dispatch.failed",
    )

    result: dict[str, Any] = {
        "ok": final_status == "completed",
        "mode": "herdr",
        "job_id": job_id,
        "role": norm_role,
        "round": eff_round,
        "profile": plan["profile"],
        "runtime": runtime_id,
        "kind": role_plan["kind"],
        "machine": machine,
        "status": final_status,
        "pane_id": terminal_addr,
        "pane_closed": bool(close_pane and terminal_addr),
        "duration_s": duration_s,
        "brief_path": str(brief_path),
        "output_path": str(target_output),
        "sentinel_path": str(sentinel_path),
    }
    if usage_summary is not None:
        result["usage"] = usage_summary
    if commits_pulled is not None:
        result["commits_pulled"] = commits_pulled
    if final_status == "completed" and norm_role in REVIEW_ROLES:
        first_line = target_output.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        result["verdict_line"] = first_line
    if norm_role == "builder":
        result["head_sha"] = _git_head_sha(wt_path)
    if final_error:
        result["error"] = final_error
    if saved_log:
        result["log_path"] = saved_log
    return result
