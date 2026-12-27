"""Tests for Antigravity token usage, per-machine dispatch slots, remote usage scan, and cleanup."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

from factory_kit.cleanup import cleanup_repo_worktrees
from factory_kit.cli.parser import main as cli_main
from factory_kit.dispatch.slots import acquire_dispatch_slot, get_dispatch_queue_state, get_dispatch_slots_dir
from factory_kit.token_usage.hooks import process_usage_hook_payload, run_usage_hook_stdin
from factory_kit.token_usage.pi import encode_pi_session_dir
from factory_kit.token_usage.pricing import estimate_cost_usd
from factory_kit.token_usage.remote_collect import collect_remote_dispatch_usage, scan_local_dispatch_usage
from factory_kit.token_usage.store import collect_for_job


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _make_agy_brain_fixture(tmp_path: Path, repo: Path, job_id: str, slug: str) -> tuple[Path, Path, Path, Path]:
    brain_dir = tmp_path / "agy_cli_brain"
    parent_id = "parent-conv-001"
    spec_id = "sub-spec-002"
    builder_id = "sub-build-003"
    research_id = "sub-research-004"

    parent_path = _write_jsonl(
        brain_dir / parent_id / ".system_generated" / "logs" / "transcript.jsonl",
        [
            # Pre-factory chat 20 minutes earlier -> must NOT be billed to the job
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-26T22:40:00Z",
                "content": "<USER_REQUEST>Audit existing tests</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T22:40:05Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 25000,
                "cache_read_tokens": 0,
                "output_tokens": 500,
                "tool_calls": [
                    {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": '"research"',
                            "Role": '"Test Auditor"',
                            "Prompt": '"Audit tests in backend/"',
                        },
                    }
                ],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-12-26T22:40:06Z",
                "content": (
                    "Created the following subagent:\n"
                    f'{{"conversationId": "{research_id}", "workspaceUris": ["file://{repo}"]}}'
                ),
            },
            # Factory job starts at 23:05Z
            {
                "step_index": 10,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T23:05:00Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 4000,
                "cache_read_tokens": 20000,
                "output_tokens": 300,
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": f'"factory-kit init-job --slug {slug} --title \\"Test cleanup\\""'},
                    }
                ],
            },
            {
                "step_index": 12,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T23:05:25Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 2000,
                "cache_read_tokens": 24000,
                "output_tokens": 400,
                "tool_calls": [
                    {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": '"factory-spec-writer"',
                            "Role": '"Factory Spec Writer"',
                            "Prompt": f'"ROOT: {repo}\\nJOB: {repo}/factory/jobs/{job_id}\\nWrite JOB/spec.md."',
                        },
                    }
                ],
            },
            {
                "step_index": 13,
                "type": "GENERIC",
                "created_at": "2026-12-26T23:05:26Z",
                "content": (
                    "Created the following subagent:\n"
                    f'{{"conversationId": "{spec_id}", "workspaceUris": ["file://{repo}"]}}'
                ),
            },
            {
                "step_index": 20,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T23:11:30Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 3000,
                "cache_read_tokens": 26000,
                "output_tokens": 500,
                "tool_calls": [
                    {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": '"factory-builder"',
                            "Role": '"Factory Builder"',
                            "Prompt": (
                                f'"ROOT: {repo}\\nJOB: {repo}/factory/jobs/{job_id}\\n'
                                f'Worktree: {repo}/.worktrees/{job_id}\\nRound 1. Write JOB/build.md."'
                            ),
                        },
                    }
                ],
            },
            {
                "step_index": 21,
                "type": "GENERIC",
                "created_at": "2026-12-26T23:11:32Z",
                "content": (
                    "Created the following subagent:\n"
                    f'{{"conversationId": "{builder_id}", "workspaceUris": ["file://{repo}"]}}'
                ),
            },
        ],
    )

    # Pre-factory research subagent (no job ID in prompt -> must be excluded)
    _write_jsonl(
        brain_dir / research_id / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-26T22:40:06Z",
                "content": f"[Message] sender={parent_id} content=Audit tests in backend/",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T22:40:10Z",
                "model": "gemini-helium-tiered-xhigh",
                "input_tokens": 90000,
                "cache_read_tokens": 0,
                "output_tokens": 1000,
            },
        ],
    )

    spec_path = _write_jsonl(
        brain_dir / spec_id / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-26T23:05:27Z",
                "content": (
                    f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-26T23:05:27Z sender={parent_id} "
                    f"content=ROOT: {repo}\nJOB: {repo}/factory/jobs/{job_id}\n"
                    "Write JOB/spec.md. Precedent: jobs/080-old/build.md and jobs/074-old/round-2/verify.md.\n"
                    "</SYSTEM_MESSAGE>"
                ),
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T23:05:30Z",
                "model": "gemini-helium-tiered-xhigh",
                "input_tokens": 18000,
                "cache_read_tokens": 0,
                "output_tokens": 600,
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T23:05:40Z",
                "model": "gemini-helium-tiered-xhigh",
                "input_tokens": 12000,
                "cache_read_tokens": 18000,
                "output_tokens": 400,
            },
        ],
    )

    builder_path = _write_jsonl(
        brain_dir / builder_id / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-26T23:11:35Z",
                "content": (
                    f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-26T23:11:35Z sender={parent_id} "
                    f"content=ROOT: {repo}\nJOB: {repo}/factory/jobs/{job_id}\n"
                    f"Worktree: {repo}/.worktrees/{job_id}\nRound 1. Implement spec.md and write JOB/build.md.\n"
                    "</SYSTEM_MESSAGE>"
                ),
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T23:11:40Z",
                "model": "gemini-helium-tiered-xhigh",
                "input_tokens": 20000,
                "cache_read_tokens": 10000,
                "output_tokens": 1500,
            },
        ],
    )
    # Unrelated debugging conversation running read-only `ls` / `factory-kit usage` on job dir -> must be excluded
    _write_jsonl(
        brain_dir / "debug-conv-999" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-26T23:15:00Z",
                "content": "<USER_REQUEST>Check why usage is missing</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T23:15:05Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 50000,
                "cache_read_tokens": 500000,
                "output_tokens": 2000,
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": f'"ls -la {repo}/factory/jobs/{job_id}/"'},
                    },
                    {
                        "name": "run_command",
                        "args": {"CommandLine": f'"factory-kit --root {repo} usage {job_id} --sync --json"'},
                    },
                ],
            },
        ],
    )

    return brain_dir, parent_path, spec_path, builder_path


def test_agy_orchestrator_subagent_collection_and_stop_hook(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk_home"))
    repo = tmp_path / "hdxhome"
    job_id = "088-test-cleanup"
    (repo / "factory" / "jobs" / job_id).mkdir(parents=True)
    (repo / "factory" / "board.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": job_id,
                        "title": "Test cleanup",
                        "stage": "build",
                        "round": 1,
                        "worktree": f".worktrees/{job_id}",
                        "started_at": "2026-12-26T23:05:00Z",
                        "updated": "2026-12-26T23:12:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    brain_dir, parent_path, spec_path, _builder_path = _make_agy_brain_fixture(tmp_path, repo, job_id, "test-cleanup")

    # 1. Antigravity Stop hook fires when spec_writer subagent completes
    hook_res = process_usage_hook_payload(
        {
            "conversationId": "sub-spec-002",
            "workspacePaths": [str(repo)],
            "transcriptPath": str(spec_path),
            "cwd": str(repo),
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
        },
        runtime="antigravity",
    )
    assert hook_res["recorded"] is True
    assert hook_res["runtime"] == "agy"
    assert hook_res["job_id"] == job_id
    assert hook_res["role"] == "spec_writer"
    assert hook_res["round"] == 0
    # 18000 + 600 + 12000 + 18000 + 400 = 49000
    assert hook_res["total_tokens"] == 49000

    # 2. run_usage_hook_stdin emits valid protojson `{}` on stdout for Antigravity
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "conversationId": "parent-conv-001",
                    "workspacePaths": [str(repo)],
                    "transcriptPath": str(parent_path),
                    "cwd": str(repo),
                }
            )
        ),
    )
    assert run_usage_hook_stdin(runtime="antigravity") == 0
    assert capsys.readouterr().out.strip() == "{}"

    # 3. Full collect_for_job scans Antigravity brain dirs cleanly with zero duplication and excludes pre-factory chat
    collected = collect_for_job(
        repo,
        job_id,
        claude_projects_dir=tmp_path / "nc",
        codex_sessions_dir=tmp_path / "ncx",
        pi_sessions_dir=tmp_path / "np",
        agy_brain_dirs=[brain_dir],
    )
    by_role = {(r["role"], r["round"]): r for r in collected["summary"]["by_role"]}
    assert set(by_role.keys()) == {("orchestrator", 0), ("spec_writer", 0), ("builder", 1)}
    # Orchestrator: step 10 (24300) + step 12 (26400) + step 20 (29500) = 80200 (step 1 excluded!)
    assert by_role[("orchestrator", 0)]["total_tokens"] == 80200
    assert by_role[("spec_writer", 0)]["total_tokens"] == 49000
    assert by_role[("builder", 1)]["total_tokens"] == 31500
    assert collected["summary"]["total_tokens"] == 80200 + 49000 + 31500
    assert collected["summary"]["estimated_cost_usd"] > 0
    assert collected["summary"]["unpriced_models"] == []

    # Verify Gemini 4 built-in pricing
    c_neon, src_neon = estimate_cost_usd(
        model="gemini-4-neon-xhigh",
        input_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=1_000_000,
        output_tokens=1_000_000,
    )
    assert src_neon == "builtin"
    assert c_neon == 18.15


def test_install_antigravity_includes_stop_usage_hook(tmp_path: Path, capsys):
    agy_dir = tmp_path / "agy-plugin"
    rc = cli_main(["install", "--target", "antigravity", "--antigravity-dir", str(agy_dir)])
    assert rc == 0
    capsys.readouterr()
    hooks = json.loads((agy_dir / "hooks.json").read_text(encoding="utf-8"))
    assert "factory-kit-guard" in hooks
    assert "factory-kit-usage" in hooks
    stop_hooks = hooks["factory-kit-usage"]["Stop"]
    assert isinstance(stop_hooks, list) and len(stop_hooks) == 1
    assert "usage-hook --runtime antigravity" in stop_hooks[0]["command"]


def test_dispatch_slots_isolated_per_machine(tmp_path: Path, monkeypatch):
    fk_home = tmp_path / "fk_home"
    fk_home.mkdir()
    monkeypatch.setenv("FACTORY_KIT_HOME", str(fk_home))
    (fk_home / "config.toml").write_text(
        "[dispatch]\nmax_active_workers = 1\n\n[machines.hd-ai]\nhc_machine = \"hd-ai\"\ndispatch_max_workers = 3\n",
        encoding="utf-8",
    )

    assert get_dispatch_slots_dir(None) == (fk_home / "dispatch-slots").resolve()
    assert get_dispatch_slots_dir("hd-ai") == (fk_home / "dispatch-slots" / "machine-hd-ai").resolve()

    with acquire_dispatch_slot("hdxhome", "088-a", "uiux", "codex", machine=None) as local_slot:
        assert local_slot == 0
        # Remote machine slot must acquire independently even while local (max=1) is full!
        with acquire_dispatch_slot("hdxhome", "088-a", "builder", "pi-remote", machine="hd-ai") as remote_slot:
            assert remote_slot == 0
            local_st = get_dispatch_queue_state(machine=None)
            remote_st = get_dispatch_queue_state(machine="hd-ai")
            assert local_st["max_active_workers"] == 1
            assert len(local_st["active"]) == 1
            assert remote_st["max_active_workers"] == 3
            assert len(remote_st["active"]) == 1


def test_remote_dispatch_usage_scan_and_collect(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk_home"))
    repo = tmp_path / "repo"
    (repo / "factory" / "jobs" / "091-remote").mkdir(parents=True)
    remote_wt = tmp_path / "remote_wt"
    remote_wt.mkdir()
    pi_dir = tmp_path / "pi_sessions"
    _write_jsonl(
        pi_dir / encode_pi_session_dir(remote_wt) / "2026-12-26_remote_pi.jsonl",
        [
            {
                "type": "message",
                "id": "m-rem-1",
                "timestamp": "2026-12-26T23:20:00Z",
                "message": {
                    "role": "assistant",
                    "model": "deepseek-v4-1-flash",
                    "provider": "hdwebsoft-proxy",
                    "usage": {
                        "input": 40000,
                        "output": 4000,
                        "cacheRead": 10000,
                        "cacheWrite": 0,
                        "cost": {"total": 0.015},
                    },
                },
            }
        ],
    )

    # 1. Local scanner (`usage-scan` backend) works without board.json
    scanned = scan_local_dispatch_usage(
        runtime_kind="pi",
        cwd=remote_wt,
        role="builder",
        round_num=1,
        job_id="091-remote",
        since_ts="2026-12-26T23:19:00Z",
        until_ts="2026-12-26T23:25:00Z",
        pi_sessions_dir=pi_dir,
    )
    assert len(scanned) == 1
    assert scanned[0].total_tokens == 54000
    assert scanned[0].role == "builder"
    assert scanned[0].round == 1

    # 2. Remote collector executes `usage-scan` over mocked `hc exec` and persists locally
    captured_cmd: list[str] = []

    def _fake_exec_remote(hc_machine: str, argv: list[str], **_kwargs):
        assert hc_machine == "hd-ai"
        captured_cmd.extend(argv)
        return {"ok": True, "stdout": json.dumps({"ok": True, "records": [r.to_dict() for r in scanned]}), "stderr": ""}

    monkeypatch.setattr("factory_kit.token_usage.remote_collect.exec_remote", _fake_exec_remote)
    persisted = collect_remote_dispatch_usage(
        repo,
        "091-remote",
        machine_info={"hc_machine": "hd-ai", "factory_kit_bin": "/home/u/.local/bin/factory-kit"},
        runtime_kind="pi",
        role="builder",
        round_num=1,
        remote_cwd="/home/u/repo/.worktrees/fk-dispatch-091-remote",
        started_at="2026-12-26T23:19:30Z",
        finished_at="2026-12-26T23:22:00Z",
    )
    assert captured_cmd[:4] == ["/home/u/.local/bin/factory-kit", "usage-scan", "--kind", "pi"]
    assert persisted is not None
    assert persisted["summary"]["total_tokens"] == 54000
    assert persisted["summary"]["estimated_cost_usd"] == 0.015


def test_cleanup_repo_worktrees_local_and_remote_safety(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk_home"))
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "dev"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    # Create 3 worktrees: merged+clean, merged+dirty, active (build)
    for jid in ("001-merged-clean", "002-merged-dirty", "003-active"):
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", f"factory/{jid}", str(repo / ".worktrees" / jid), "dev"],
            check=True,
            capture_output=True,
        )
    (repo / ".worktrees" / "002-merged-dirty" / "wip.txt").write_text("uncommitted", encoding="utf-8")

    (repo / "factory").mkdir(parents=True)
    (repo / "factory" / "board.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {"id": "001-merged-clean", "stage": "merged", "branch": "factory/001-merged-clean", "worktree": ".worktrees/001-merged-clean"},
                    {"id": "002-merged-dirty", "stage": "merged", "branch": "factory/002-merged-dirty", "worktree": ".worktrees/002-merged-dirty"},
                    {"id": "003-active", "stage": "build", "branch": "factory/003-active", "worktree": ".worktrees/003-active"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (repo / "factory" / "config.json").write_text(
        json.dumps(
            {
                "remote": {
                    "machines": {
                        "hd-ai": {"root_path": "/remote/repo", "warm_worktree": ".worktrees/_verify-runner"}
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    remote_removed_cmds: list[str] = []

    def _fake_check_remote(_root: Path, machine_id: str):
        return {"id": machine_id, "hc_machine": "hd-ai", "online": True}

    def _fake_exec_remote(_hc: str, argv: list[str], **_kwargs):
        cmd_str = " ".join(argv)
        if "ls -1" in cmd_str:
            return {
                "ok": True,
                "stdout": "_verify-runner\nfk-dispatch-001-merged-clean\nfk-dispatch-003-active\n",
                "stderr": "",
            }
        if "worktree remove" in cmd_str:
            remote_removed_cmds.append(cmd_str)
            return {"ok": True, "stdout": "", "stderr": ""}
        return {"ok": True, "stdout": "", "stderr": ""}

    monkeypatch.setattr("factory_kit.cleanup.check_remote_machine", _fake_check_remote)
    monkeypatch.setattr("factory_kit.cleanup.exec_remote", _fake_exec_remote)

    # Dry run touches nothing
    dry = cleanup_repo_worktrees(repo, include_remote=True, delete_branches=True, dry_run=True)
    assert len(dry["local_removed"]) == 1 and dry["local_removed"][0]["job_id"] == "001-merged-clean"
    assert len(dry["local_skipped"]) == 1 and dry["local_skipped"][0]["reason"] == "dirty_worktree"
    assert (repo / ".worktrees" / "001-merged-clean").exists()
    assert remote_removed_cmds == []

    # Real run removes clean merged worktree + branch + merged remote fk-dispatch only (keeps dirty, active, and _verify-runner)
    real = cleanup_repo_worktrees(repo, include_remote=True, delete_branches=True, dry_run=False)
    assert [x["job_id"] for x in real["local_removed"]] == ["001-merged-clean"]
    assert [x["job_id"] for x in real["local_skipped"]] == ["002-merged-dirty"]
    assert real["branches_deleted"] == ["factory/001-merged-clean"]
    assert not (repo / ".worktrees" / "001-merged-clean").exists()
    assert (repo / ".worktrees" / "002-merged-dirty").exists()
    assert (repo / ".worktrees" / "003-active").exists()

    assert len(real["remote"]) == 1
    assert [x["job_id"] for x in real["remote"][0]["removed"]] == ["001-merged-clean"]
    assert [x["job_id"] for x in real["remote"][0]["skipped"]] == ["003-active"]
    assert len(remote_removed_cmds) == 1
    assert "_verify-runner" not in remote_removed_cmds[0]
