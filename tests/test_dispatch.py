"""Tests for Phase 1 multi-runtime routing and Herdr (`hc`) dispatch."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from factory_kit.config import (
    get_dispatch_config,
    get_runtimes_config,
    register_project_in_config,
    save_global_config,
)
from factory_kit.dispatch import (
    acquire_dispatch_slot,
    dispatch_role,
    get_dispatch_queue_state,
    parse_route_overrides,
    plan_route,
)
from factory_kit.ingest import RepoBoardStore
from factory_kit.workflow import workflow_init_job, workflow_transition


def _make_repo(tmp_path: Path, routing: dict[str, Any] | None = None) -> Path:
    repo = tmp_path / "demo-repo"
    (repo / "factory").mkdir(parents=True)
    cfg: dict[str, Any] = {
        "project": {"slug": "demo-repo", "name": "demo-repo", "stack": "generic", "forge": "manual"},
        "policy": {"base_branch": "origin/dev"},
    }
    if routing is not None:
        cfg["routing"] = routing
    (repo / "factory" / "config.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


def _setup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, runtimes: dict[str, Any], dispatch: dict[str, Any] | None = None) -> Path:
    home = tmp_path / "fk-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FACTORY_KIT_HOME", str(home))
    cfg: dict[str, Any] = {
        "dispatch": dispatch or {"max_active_workers": 2, "close_pane_on_done": True},
        "runtimes": runtimes,
        "projects": [],
    }
    save_global_config(cfg)
    return home


def test_save_and_load_global_dispatch_and_runtimes_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_home(
        tmp_path,
        monkeypatch,
        runtimes={
            "claude-opus": {"argv": ["claude", "--model", "opus"], "kind": "claude"},
            "codex": {"argv": ["codex", "--no-daemon"], "kind": "codex", "machine": "", "env": {"FOO": "bar"}},
            "agy-gemini": {"argv": ["agy", "--mode", "auto"]},
            "hd-agent": {"argv": ["hd-agent"]},
        },
        dispatch={"max_active_workers": 2, "close_pane_on_done": True, "default_timeout_s": 900},
    )

    # Registering a project must preserve [dispatch] and [runtimes.*]
    register_project_in_config(
        {
            "slug": "demo",
            "name": "demo",
            "root_path": str(tmp_path / "demo"),
            "stack": "generic",
            "forge": "manual",
            "base_branch": "origin/dev",
        }
    )

    disp = get_dispatch_config()
    assert disp["max_active_workers"] == 2
    assert disp["close_pane_on_done"] is True
    assert disp["default_timeout_s"] == 900

    rts = get_runtimes_config()
    assert rts["claude-opus"]["kind"] == "claude"
    assert rts["codex"]["argv"] == ["codex", "--no-daemon"]
    assert rts["codex"]["env"] == {"FOO": "bar"}
    assert rts["agy-gemini"]["kind"] == "agy"
    assert rts["hd-agent"]["kind"] == "pi"


def test_plan_route_precedence_save_and_transition_preserves_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(
        tmp_path,
        monkeypatch,
        runtimes={
            "claude-opus": {"argv": ["claude", "--model", "opus"], "kind": "claude"},
            "codex": {"argv": ["codex", "--no-daemon"], "kind": "codex"},
        },
    )
    repo = _make_repo(
        tmp_path,
        routing={
            "default_profile": "inline",
            "profiles": {
                "inline": {},
                "cross-review": {"principal": "codex"},
            },
        },
    )

    monkeypatch.setattr("factory_kit.dispatch.routing.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr("factory_kit.dispatch.routing._find_local_binary", lambda exe: f"/usr/local/bin/{exe}")

    init_out = workflow_init_job(
        repo,
        slug="login-flow",
        title="Login flow",
        feature="Add login flow",
        profile="cross-review",
        route_overrides=parse_route_overrides(["spec-writer=claude-opus"]),
        sync_db=False,
    )
    job_id = init_out["id"]
    assert init_out["profile"] == "cross-review"
    assert init_out["routes"]["principal"] == "codex"
    assert init_out["routes"]["spec_writer"] == "claude-opus"
    assert init_out["routes"]["builder"] == "inline"

    # Explicit --route can override a profiled role back to inline
    overridden = plan_route(repo, job_id, route_overrides={"principal": "inline"})
    assert overridden["ready"] is True
    assert overridden["roles"]["principal"]["mode"] == "inline"
    assert overridden["roles"]["spec_writer"]["mode"] == "herdr"

    # Transitioning under a Herdr pane must preserve saved profile/routes in board.json
    monkeypatch.setenv("HC_TERMINAL_ID", "t99")
    workflow_transition(repo, job_id, stage="build", round_num=1)
    store = RepoBoardStore(repo, project_slug="demo-repo")
    job = store.get_job(job_id)
    assert job["runtime"]["pane_id"] == "t99"
    assert job["runtime"]["profile"] == "cross-review"
    assert job["runtime"]["routes"]["principal"] == "codex"


def test_plan_route_codex_auto_no_daemon_remote_guard_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(
        tmp_path,
        monkeypatch,
        runtimes={
            "codex-bare": {"argv": ["codex"], "kind": "codex"},
            "remote-box": {"argv": ["codex", "--no-daemon"], "kind": "codex", "machine": "mac-mini"},
        },
        dispatch={"fallback_to_inline": False},
    )
    repo = _make_repo(
        tmp_path,
        routing={
            "default_profile": "inline",
            "profiles": {
                "inline": {},
                "codex-test": {"principal": "codex-bare"},
                "remote-test": {"principal": "remote-box"},
            },
        },
    )
    monkeypatch.setattr("factory_kit.dispatch.routing.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr("factory_kit.dispatch.routing._find_local_binary", lambda exe: f"/usr/local/bin/{exe}")

    plan = plan_route(repo, profile="codex-test")
    assert plan["ready"] is True
    assert "--no-daemon" in plan["roles"]["principal"]["argv"]
    assert any("--no-daemon" in w for w in plan["warnings"])

    remote_plan = plan_route(repo, profile="remote-test")
    assert remote_plan["ready"] is False
    assert any("remote.machines.mac-mini.root_path" in e for e in remote_plan["errors"])

    # Fallback to inline when hc is unavailable and fallback_to_inline=True
    _setup_home(
        tmp_path,
        monkeypatch,
        runtimes={"codex-bare": {"argv": ["codex", "--no-daemon"], "kind": "codex"}},
        dispatch={"fallback_to_inline": True},
    )
    monkeypatch.setattr("factory_kit.dispatch.routing.resolve_herdr_backend", lambda: None)
    fb_plan = plan_route(repo, profile="codex-test")
    assert fb_plan["ready"] is True
    assert fb_plan["roles"]["principal"]["mode"] == "inline"
    assert fb_plan["roles"]["principal"]["fallback_from"] == "codex-bare"


def test_dispatch_inline_noop_and_dry_run_renders_brief(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(
        tmp_path,
        monkeypatch,
        runtimes={"codex": {"argv": ["codex", "--no-daemon"], "kind": "codex"}},
    )
    repo = _make_repo(
        tmp_path,
        routing={
            "default_profile": "cross-review",
            "profiles": {"inline": {}, "cross-review": {"principal": "codex"}},
        },
    )
    monkeypatch.setattr("factory_kit.dispatch.routing.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr("factory_kit.dispatch.routing._find_local_binary", lambda exe: f"/usr/local/bin/{exe}")

    init_out = workflow_init_job(repo, slug="demo-feat", title="Demo feat", sync_db=False)
    job_id = init_out["id"]
    wt = repo / ".worktrees" / job_id
    wt.mkdir(parents=True)

    # Builder is inline -> immediate no-op response
    inline_res = dispatch_role(repo, job_id, role="builder", round_num=1, worktree=wt)
    assert inline_res["ok"] is True
    assert inline_res["mode"] == "inline"

    # Principal is codex -> dry_run writes brief and does not spawn hc
    dry = dispatch_role(
        repo,
        job_id,
        role="principal",
        round_num=1,
        worktree=wt,
        picked_reviewers=["principal", "uiux"],
        dry_run=True,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["runtime"] == "codex"
    assert dry["close_pane_on_done"] is True
    brief_path = Path(dry["brief_path"])
    assert brief_path.exists()
    brief_text = brief_path.read_text(encoding="utf-8")
    assert "Picked reviewers**: principal, uiux" in brief_text
    assert "review-principal.md" in brief_text
    assert "r1-principal.done" in brief_text


def test_dispatch_role_herdr_lifecycle_closes_pane_and_handles_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(
        tmp_path,
        monkeypatch,
        runtimes={"codex": {"argv": ["codex", "--no-daemon"], "kind": "codex"}},
        dispatch={"max_active_workers": 2, "close_pane_on_done": True},
    )
    repo = _make_repo(
        tmp_path,
        routing={
            "default_profile": "cross-review",
            "profiles": {"inline": {}, "cross-review": {"principal": "codex"}},
        },
    )
    monkeypatch.setattr("factory_kit.dispatch.routing.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr("factory_kit.dispatch.routing._find_local_binary", lambda exe: f"/usr/local/bin/{exe}")

    init_out = workflow_init_job(repo, slug="files-storage-key-index", title="Review test", sync_db=False)
    job_id = init_out["id"]
    wt = repo / ".worktrees" / job_id
    wt.mkdir(parents=True)

    calls: dict[str, Any] = {"spawned": [], "sent": [], "killed": [], "notified": []}
    wait_step = {"count": 0}
    target_review = repo / "factory" / "jobs" / job_id / "round-1" / "review-principal.md"
    sentinel = repo / "factory" / "jobs" / job_id / "dispatches" / "r1-principal.done"

    def fake_spawn(**kwargs: Any) -> dict[str, Any]:
        calls["spawned"].append(kwargs)
        return {"address": "t42", "name": kwargs["name"], "state": "live", "status": "idle"}

    def fake_get(target: str, **kwargs: Any) -> dict[str, Any]:
        # First call (startup check) -> idle; 2nd call -> blocked; 3rd call -> idle + completed files
        if wait_step["count"] == 2:
            return {"address": target, "state": "live", "status": "blocked"}
        return {"address": target, "state": "live", "status": "idle"}

    def fake_wait(target: str, **kwargs: Any) -> dict[str, Any]:
        wait_step["count"] += 1
        if wait_step["count"] >= 3:
            target_review.parent.mkdir(parents=True, exist_ok=True)
            target_review.write_text("VERDICT: PASS\n\nLooks clean.\n", encoding="utf-8")
            sentinel.write_text("DONE\n", encoding="utf-8")
        return {"ok": True, "reason": "settled", "status": "idle", "state": "live"}

    def fake_send(target: str, text: str, **kwargs: Any) -> dict[str, Any]:
        calls["sent"].append((target, text))
        return {"ok": True, "address": target}

    def fake_kill(target: str, **kwargs: Any) -> dict[str, Any]:
        calls["killed"].append((target, kwargs))
        return {"ok": True, "address": target, "killed": True, "removed": True, "errors": []}

    def fake_notify(title: str, body: str = "", **kwargs: Any) -> bool:
        calls["notified"].append((title, body))
        return True

    monkeypatch.setattr("factory_kit.dispatch.runner.spawn_worker_terminal", fake_spawn)
    monkeypatch.setattr("factory_kit.dispatch.runner.get_terminal", fake_get)
    monkeypatch.setattr("factory_kit.dispatch.runner.wait_terminal", fake_wait)
    monkeypatch.setattr("factory_kit.dispatch.runner.send_terminal_text", fake_send)
    monkeypatch.setattr("factory_kit.dispatch.runner.kill_terminal", fake_kill)
    monkeypatch.setattr("factory_kit.dispatch.runner.notify", fake_notify)
    monkeypatch.setattr("factory_kit.dispatch.runner.time.sleep", lambda _s: None)

    res = dispatch_role(repo, job_id, role="principal", round_num=1, worktree=wt)
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["pane_id"] == "t42"
    assert res["pane_closed"] is True
    assert res["verdict_line"] == "VERDICT: PASS"
    assert len(calls["sent"]) == 1
    assert len(calls["notified"]) == 1
    assert len(calls["killed"]) == 1
    assert calls["killed"][0][0] == "t42"
    assert calls["killed"][0][1]["remove"] is True
    # hc rejects names over 32 characters; role and round must survive shortening
    assert re.fullmatch(r"fk-001-files-[a-z-]+-principal-r1", calls["spawned"][0]["name"])
    assert len(calls["spawned"][0]["name"]) <= 32

    # Verify history recorded in board.json
    store = RepoBoardStore(repo, project_slug="demo-repo")
    job = store.get_job(job_id)
    dispatches = job["runtime"]["dispatches"]
    assert len(dispatches) == 1
    assert dispatches[0]["role"] == "principal"
    assert dispatches[0]["runtime"] == "codex"
    assert dispatches[0]["status"] == "completed"

    # With keep_pane=True, kill_terminal must NOT be called
    calls["killed"].clear()
    wait_step["count"] = 2
    res_keep = dispatch_role(repo, job_id, role="principal", round_num=1, worktree=wt, keep_pane=True)
    assert res_keep["ok"] is True
    assert res_keep["pane_closed"] is False
    assert calls["killed"] == []


def test_dispatch_slot_queue_acquires_and_releases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_home(tmp_path, monkeypatch, runtimes={}, dispatch={"max_active_workers": 2})
    with acquire_dispatch_slot("demo", "001-a", "principal", "codex", max_active_workers=2, poll_ms=50) as slot:
        assert slot == 0
        st = get_dispatch_queue_state()
        assert st["max_active_workers"] == 2
        assert len(st["active"]) == 1
        assert st["active"][0]["role"] == "principal"

    st_after = get_dispatch_queue_state()
    assert st_after["active"] == []


def test_dispatch_agy_one_shot_print_mode_and_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(
        tmp_path,
        monkeypatch,
        runtimes={"agy-bare": {"argv": ["agy", "--model", "Gemini Neon (High)"]}},
        dispatch={"max_active_workers": 2, "close_pane_on_done": True},
    )
    repo = _make_repo(
        tmp_path,
        routing={
            "default_profile": "agy-review",
            "profiles": {"inline": {}, "agy-review": {"uiux": "agy-bare"}},
        },
    )
    monkeypatch.setattr("factory_kit.dispatch.routing.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr("factory_kit.dispatch.routing._find_local_binary", lambda exe: f"/usr/local/bin/{exe}")

    plan = plan_route(repo, profile="agy-review")
    assert plan["ready"] is True
    assert "--mode" in plan["roles"]["uiux"]["argv"]
    assert any("--mode auto" in w for w in plan["warnings"])

    init_out = workflow_init_job(repo, slug="agy-ui-check", title="Agy UI check", sync_db=False)
    job_id = init_out["id"]
    wt = repo / ".worktrees" / job_id
    wt.mkdir(parents=True)
    job_dir = repo / "factory" / "jobs" / job_id

    dry = dispatch_role(repo, job_id, role="uiux", round_num=1, worktree=wt, dry_run=True)
    assert dry["ok"] is True
    assert dry["one_shot"] is True
    assert "-p" in dry["argv"]
    assert "--output-format" in dry["argv"]
    assert "json" in dry["argv"]
    assert "--add-dir" in dry["argv"]
    assert str(job_dir.resolve()) in dry["argv"]
    assert str(repo.resolve()) in dry["argv"]

    target_review = job_dir / "round-1" / "review-uiux.md"
    sentinel = job_dir / "dispatches" / "r1-uiux.done"
    calls: dict[str, Any] = {"spawned": [], "sent": [], "killed": []}

    def fake_spawn(**kwargs: Any) -> dict[str, Any]:
        calls["spawned"].append(kwargs)
        return {"address": "t77", "name": kwargs["name"], "state": "live", "status": ""}

    def fake_wait(target: str, **kwargs: Any) -> dict[str, Any]:
        target_review.parent.mkdir(parents=True, exist_ok=True)
        target_review.write_text("VERDICT: PASS\n\nUI looks good.\n", encoding="utf-8")
        sentinel.write_text("DONE\n", encoding="utf-8")
        return {"ok": True, "reason": "finished", "status": "", "state": "finished"}

    def fake_get(target: str, **kwargs: Any) -> dict[str, Any]:
        return {"address": target, "state": "finished", "status": ""}

    # Simulate warning noise + PTY column-wrapped JSON output from `agy -p --output-format json`
    wrapped_json = (
        'warning: Invalid "unsandboxed" permission rules found\n'
        '{"conversation_id":"conv-agy-1","status":"SUCCESS","response":"Done",'
        '\n"duration_seconds":4.2,"num_turns":3,"usage":{"input_tokens":12000,'
        '\n"output_tokens":450,"thinking_tokens":300,"cache_read_tokens":2000,"total_tokens":14450}}\n'
    )

    monkeypatch.setattr("factory_kit.dispatch.runner.spawn_worker_terminal", fake_spawn)
    monkeypatch.setattr("factory_kit.dispatch.runner.wait_terminal", fake_wait)
    monkeypatch.setattr("factory_kit.dispatch.runner.get_terminal", fake_get)
    monkeypatch.setattr(
        "factory_kit.dispatch.runner.send_terminal_text",
        lambda target, text, **kw: calls["sent"].append((target, text)),
    )
    monkeypatch.setattr(
        "factory_kit.dispatch.runner.read_agent_output",
        lambda target, **kw: {"pane_id": target, "text": wrapped_json},
    )
    monkeypatch.setattr(
        "factory_kit.dispatch.runner.kill_terminal",
        lambda target, **kw: calls["killed"].append(target) or {"ok": True},
    )

    res = dispatch_role(repo, job_id, role="uiux", round_num=1, worktree=wt)
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["verdict_line"] == "VERDICT: PASS"
    assert calls["sent"] == []  # One-shot print mode must not send prompt via hc send
    assert calls["killed"] == ["t77"]
    assert res["usage"]["total_tokens"] == 14450
    assert res["usage"]["models"] == ["Gemini Neon (High)"]

    usage_file = job_dir / "usage.json"
    assert usage_file.exists()
    usage_data = json.loads(usage_file.read_text(encoding="utf-8"))
    assert len(usage_data["records"]) == 1
    rec = usage_data["records"][0]
    assert rec["runtime"] == "agy"
    assert rec["provider"] == "antigravity"
    assert rec["role"] == "uiux"
    assert rec["round"] == 1
    assert rec["session_id"] == "conv-agy-1"
    assert rec["input_tokens"] == 12000
    assert rec["cache_read_tokens"] == 2000
    assert rec["output_tokens"] == 450
    assert rec["reasoning_tokens"] == 300
