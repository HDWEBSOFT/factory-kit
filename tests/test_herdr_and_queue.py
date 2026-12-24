"""Tests for Herdr CLI adapter and cross-repo Global Verify Queue."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from factory_kit.adapters import herdr
from factory_kit.verify_queue import acquire_verify_slot, get_verify_queue_state


def _fake_completed(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["herdr"], returncode=rc, stdout=stdout, stderr=stderr)


def test_herdr_context_and_metadata(monkeypatch) -> None:
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "w2")
    monkeypatch.setenv("HERDR_TAB_ID", "w2:t1")
    monkeypatch.setenv("HERDR_PANE_ID", "w2:p5")

    ctx = herdr.current_herdr_context()
    assert ctx is not None
    assert ctx["kind"] == "herdr"
    assert ctx["pane_id"] == "w2:p5"
    assert ctx["workspace_id"] == "w2"

    calls: list[list[str]] = []
    monkeypatch.setattr(herdr, "resolve_herdr_backend", lambda: ("legacy", "/usr/local/bin/herdr"))
    monkeypatch.setattr(
        herdr.subprocess,
        "run",
        lambda cmd, **_kw: (calls.append(list(cmd)), _fake_completed("{}") )[1],
    )

    assert herdr.report_job_metadata("w2:p5", project_slug="hdxpay", job_id="003-shell", stage="build", round_num=2)
    assert any("--source" in c and "factory-kit" in c and "factory_job=003-shell" in c for c in calls)

    assert herdr.clear_job_metadata("w2:p5")
    assert any("--clear-token" in c and "--clear-title" in c for c in calls)


def test_herdr_core_hc_context_list_labels_and_controls(monkeypatch) -> None:
    monkeypatch.setenv("HC_TERMINAL_ID", "t1b")
    ctx = herdr.current_herdr_context()
    assert ctx is not None
    assert ctx["kind"] == "herdr-core"
    assert ctx["pane_id"] == "t1b"

    calls: list[list[str]] = []
    sample_ls = json.dumps(
        {
            "terminals": [
                {"address": "t1", "agent": "zsh", "cwd": "/repo/a", "state": "live", "where": "a / 1"},
                {"address": "t1b", "agent": "claude-code", "cwd": "/repo/ewebinar", "state": "live", "status": "idle", "where": "ewebinar / 1"},
                {"address": "t9", "agent": "claude-code", "cwd": "/repo/old", "state": "finished", "status": "done"},
            ]
        }
    )

    def _fake_run(cmd, **_kw):
        calls.append(list(cmd))
        if cmd[1:3] == ["ls", "--json"]:
            return _fake_completed(sample_ls)
        if cmd[1] == "read":
            return _fake_completed("screen line 1\nscreen line 2\n")
        return _fake_completed("{}")

    monkeypatch.setattr(herdr, "resolve_herdr_backend", lambda: ("hc", "/Users/q/.local/bin/hc"))
    monkeypatch.setattr(herdr, "resolve_herdr_app_binary", lambda: "/Users/q/.local/bin/herdr-app")
    monkeypatch.setattr(herdr.subprocess, "run", _fake_run)
    herdr.invalidate_agents_cache()

    agents = herdr.list_agents(use_cache=False)
    assert len(agents) == 1
    assert agents[0]["pane_id"] == "t1b"
    assert agents[0]["agent"] == "claude-code"
    assert agents[0]["status"] == "idle"
    assert agents[0]["workspace_id"] == "ewebinar / 1"

    assert herdr.report_job_metadata("t1b", project_slug="ewebinar", job_id="001-demo", stage="build", round_num=1)
    assert any(c[:3] == ["/Users/q/.local/bin/hc", "label", "t1b"] and "factory_job=001-demo" in c for c in calls)

    assert herdr.clear_job_metadata("t1b")
    assert any(c[:3] == ["/Users/q/.local/bin/hc", "label", "t1b"] and "factory_job=" in c for c in calls)

    snap = herdr.read_agent_output("t1b", lines=100)
    assert "screen line 1" in snap["text"]

    sent = herdr.send_prompt("t1b", "continue")
    assert sent["ok"] is True
    assert any(c[:4] == ["/Users/q/.local/bin/hc", "send", "--json", "t1b"] for c in calls)

    keys_res = herdr.send_keys("t1b", ["y", "enter"])
    assert keys_res["ok"] is True
    assert any(c[:5] == ["/Users/q/.local/bin/hc", "keys", "--json", "t1b", "y"] for c in calls)

    foc = herdr.focus_agent("t1b")
    assert foc["ok"] is True
    assert any(c[:5] == ["/Users/q/.local/bin/herdr-app", "do", "agent.focus", "--terminal", "t1b"] for c in calls)


def test_herdr_notify_stage_transition_dedup(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / ".factory-kit"))
    monkeypatch.setattr(herdr, "resolve_herdr_backend", lambda: ("legacy", "/usr/local/bin/herdr"))
    calls: list[list[str]] = []
    monkeypatch.setattr(
        herdr.subprocess,
        "run",
        lambda cmd, **_kw: (calls.append(list(cmd)), _fake_completed("{}") )[1],
    )

    assert herdr.notify_stage_transition("ewebinar", "001-demo", "build", "needs-human", title="Demo") is True
    assert len(calls) == 1
    assert "--sound" in calls[0] and "request" in calls[0]

    # Same stage should not notify again
    assert herdr.notify_stage_transition("ewebinar", "001-demo", "needs-human", "needs-human", title="Demo") is False
    assert len(calls) == 1


def test_herdr_disabled_in_config_skips_binary(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / ".factory-kit"))
    from factory_kit.config import save_global_config

    save_global_config({"herdr": {"enabled": False}, "projects": []})
    st = herdr.herdr_status()
    assert st["enabled"] is False
    assert st["available"] is False
    assert st["agents"] == []


def test_herdr_key_allowlist() -> None:
    assert herdr.validate_keys(["Y", "Enter", "escape", "ctrl+c"]) == ["y", "enter", "esc", "ctrl+c"]
    with pytest.raises(herdr.HerdrError) as exc_info:
        herdr.validate_keys(["rm -rf /"])
    assert exc_info.value.code == "disallowed_key"
    with pytest.raises(herdr.HerdrError):
        herdr.validate_keys([])
    with pytest.raises(herdr.HerdrError):
        herdr.validate_keys(["enter"] * 9)


def test_herdr_resolve_and_prompt_guards(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "ewebinar"
    wt = repo / ".worktrees" / "001-demo"
    wt.mkdir(parents=True)

    agents = [
        {"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1", "agent": "claude", "status": "blocked", "cwd": str(wt), "foreground_cwd": str(wt)},
        {"pane_id": "w1:p2", "workspace_id": "w1", "tab_id": "w1:t1", "agent": "claude", "status": "working", "cwd": str(repo), "foreground_cwd": str(repo)},
        {"pane_id": "w1:p3", "workspace_id": "w1", "tab_id": "w1:t1", "agent": "claude", "status": "idle", "cwd": str(repo), "foreground_cwd": str(repo)},
    ]

    # Inferred by worktree cwd when unbound
    res_inferred = herdr.resolve_agent_for_job(runtime=None, project_root=repo, worktree=".worktrees/001-demo", agents=agents)
    assert res_inferred["binding_mode"] == "inferred"
    assert res_inferred["agent"]["pane_id"] == "w1:p1"

    # Explicit bound match
    res_bound = herdr.resolve_agent_for_job(runtime={"pane_id": "w1:p2"}, project_root=repo, worktree=".worktrees/001-demo", agents=agents)
    assert res_bound["binding_mode"] == "bound"
    assert res_bound["agent"]["pane_id"] == "w1:p2"

    # Stale binding
    res_stale = herdr.resolve_agent_for_job(runtime={"pane_id": "w9:p9"}, project_root=repo, worktree="", agents=agents)
    assert res_stale["binding_mode"] == "unbound"
    assert res_stale["stale_binding"] is True

    # Prompt state guards
    monkeypatch.setattr(herdr, "resolve_herdr_backend", lambda: ("legacy", "/usr/local/bin/herdr"))
    monkeypatch.setattr(herdr, "list_agents", lambda **_kw: agents)
    monkeypatch.setattr(herdr.subprocess, "run", lambda cmd, **_kw: _fake_completed(json.dumps({"ok": True})))

    with pytest.raises(herdr.HerdrError) as blocked_err:
        herdr.send_prompt("w1:p1", "hello")
    assert blocked_err.value.code == "agent_blocked"
    assert blocked_err.value.status_code == 409

    with pytest.raises(herdr.HerdrError) as working_err:
        herdr.send_prompt("w1:p2", "hello", force=False)
    assert working_err.value.code == "agent_working"
    assert working_err.value.status_code == 409

    ok_forced = herdr.send_prompt("w1:p2", "hello", force=True)
    assert ok_forced["ok"] is True

    ok_idle = herdr.send_prompt("w1:p3", "continue")
    assert ok_idle["ok"] is True


def test_global_verify_queue_serializes_slots(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / ".factory-kit"))
    events: list[str] = []
    first_entered = threading.Event()
    second_waiting = threading.Event()

    def worker_one() -> None:
        with acquire_verify_slot("repo-a", "001-a", tmp_path, max_concurrent=1, poll_ms=50) as slot:
            assert slot == 0
            events.append("one-start")
            first_entered.set()
            second_waiting.wait(timeout=3.0)
            time.sleep(0.08)
            events.append("one-end")

    def worker_two() -> None:
        assert first_entered.wait(timeout=3.0)
        with acquire_verify_slot(
            "repo-b",
            "002-b",
            tmp_path,
            max_concurrent=1,
            poll_ms=50,
            on_wait=lambda _active: second_waiting.set(),
        ) as slot:
            assert slot == 0
            events.append("two-start")
            events.append("two-end")

    t1 = threading.Thread(target=worker_one)
    t2 = threading.Thread(target=worker_two)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert events == ["one-start", "one-end", "two-start", "two-end"]
    final_state = get_verify_queue_state()
    assert final_state["active"] == []
    assert final_state["queued"] == []


def test_global_verify_queue_hot_reloads_max_concurrent(monkeypatch, tmp_path: Path) -> None:
    from factory_kit.config import save_global_config

    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / ".factory-kit"))
    save_global_config({"verify": {"max_concurrent": 1, "queue_poll_ms": 50}, "projects": []})

    first_entered = threading.Event()
    second_waiting = threading.Event()
    second_entered = threading.Event()
    release_first = threading.Event()
    acquired_slots: dict[str, int | None] = {}

    def worker_one() -> None:
        with acquire_verify_slot("repo-a", "001-a", tmp_path) as slot:
            acquired_slots["one"] = slot
            first_entered.set()
            assert second_entered.wait(timeout=3.0)
            release_first.wait(timeout=3.0)

    def worker_two() -> None:
        assert first_entered.wait(timeout=3.0)
        with acquire_verify_slot(
            "repo-b",
            "002-b",
            tmp_path,
            on_wait=lambda _active: second_waiting.set(),
        ) as slot:
            acquired_slots["two"] = slot
            second_entered.set()

    t1 = threading.Thread(target=worker_one)
    t2 = threading.Thread(target=worker_two)
    t1.start()
    t2.start()

    assert second_waiting.wait(timeout=3.0)
    # Increase max_concurrent while worker_one still holds slot 0
    save_global_config({"verify": {"max_concurrent": 2, "queue_poll_ms": 50}, "projects": []})

    assert second_entered.wait(timeout=3.0)
    release_first.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert acquired_slots == {"one": 0, "two": 1}
    final_state = get_verify_queue_state()
    assert final_state["max_concurrent"] == 2
    assert final_state["active"] == []
    assert final_state["queued"] == []


def test_herdr_companion_mod_install_status_and_uninstall(monkeypatch, tmp_path: Path) -> None:
    from factory_kit import herdr_mod

    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / ".factory-kit"))
    fake_herdr_home = tmp_path / "herdr-app"
    monkeypatch.setattr(herdr_mod, "resolve_herdr_app_binary", lambda: None)

    before = herdr_mod.herdr_mod_status(fake_herdr_home)
    assert before["installed"] is False

    installed = herdr_mod.install_herdr_mod(
        herdr_app_home=fake_herdr_home,
        api_base="http://127.0.0.1:8799/",
        run_check=True,
    )
    assert installed["installed"] is True
    assert installed["api_base"] == "http://127.0.0.1:8799"
    assert installed["check"]["ran"] is False

    mod_dir = fake_herdr_home / "mods" / "factory-kit"
    assert (mod_dir / "main.js").is_file()
    assert (mod_dir / "mod.json").is_file()
    cfg = json.loads((mod_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg["apiBase"] == "http://127.0.0.1:8799"
    manifest = json.loads((mod_dir / "mod.json").read_text(encoding="utf-8"))
    assert manifest["place"] == "none"
    assert any(p["command"] == "mod.open" for p in manifest["palette"])

    mid = herdr_mod.herdr_mod_status(fake_herdr_home)
    assert mid["installed"] is True
    assert mid["api_base"] == "http://127.0.0.1:8799"

    removed = herdr_mod.uninstall_herdr_mod(herdr_app_home=fake_herdr_home)
    assert removed["removed"] is True
    assert not mod_dir.exists()
    assert herdr_mod.herdr_mod_status(fake_herdr_home)["installed"] is False

