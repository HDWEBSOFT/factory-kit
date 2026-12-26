"""Tests for Phase 2 FastAPI Agent Bridge endpoints, CSRF security, and DB migration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from factory_kit.config import register_project_in_config
from factory_kit.db.session import create_db_engine, init_db
from factory_kit.server import create_app


def _setup_repo_and_app(monkeypatch, tmp_path: Path) -> tuple[TestClient, Path, str]:
    home = tmp_path / ".factory-kit"
    monkeypatch.setenv("FACTORY_KIT_HOME", str(home))
    repo = tmp_path / "demo"
    (repo / "factory").mkdir(parents=True)
    (repo / "factory" / "board.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "001-bridge",
                        "title": "Test Agent Bridge",
                        "branch": "factory/001-bridge",
                        "worktree": ".worktrees/001-bridge",
                        "stage": "needs-human",
                        "round": 1,
                        "checks": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    register_project_in_config(
        {
            "slug": "demo",
            "name": "Demo",
            "root_path": str(repo),
            "stack": "generic",
            "forge": "github",
            "base_branch": "origin/dev",
        }
    )
    token = "test-csrf-token-123"
    app = create_app(database_url=f"sqlite:///{home / 'factory.db'}", watch=False, csrf_token=token)
    return TestClient(app), repo, token


def test_agent_bridge_csrf_bind_prompt_keys_focus(monkeypatch, tmp_path: Path) -> None:
    fake_agents = [
        {
            "pane_id": "w1:p4",
            "workspace_id": "w1",
            "tab_id": "w1:t2",
            "terminal_id": "term-4",
            "agent": "claude",
            "display_agent": "claude",
            "name": "builder",
            "status": "idle",
            "cwd": str(tmp_path / "demo"),
            "foreground_cwd": str(tmp_path / "demo"),
            "focused": False,
            "interactive_ready": True,
            "title": "Claude",
            "tokens": {},
        }
    ]
    monkeypatch.setattr(
        "factory_kit.server.herdr_status",
        lambda: {"available": True, "binary": "/Users/q/.local/bin/hc", "version": "hc 0.1.23", "error": None, "agents": fake_agents},
    )
    monkeypatch.setattr("factory_kit.server.list_agents", lambda **_kw: fake_agents)
    monkeypatch.setattr("factory_kit.server.report_job_metadata", lambda *_a, **_kw: True)
    monkeypatch.setattr("factory_kit.server.send_prompt", lambda pane_id, text, force=False: {"ok": True, "pane_id": pane_id, "status_before": "idle"})
    monkeypatch.setattr("factory_kit.server.send_keys", lambda pane_id, keys: {"ok": True, "pane_id": pane_id, "keys": keys})
    monkeypatch.setattr("factory_kit.server.focus_agent", lambda pane_id: {"ok": True, "pane_id": pane_id})

    client, repo, token = _setup_repo_and_app(monkeypatch, tmp_path)
    with client:
        # CSRF rejected without token
        r_no_tok = client.post("/api/jobs/demo/001-bridge/agent/bind", json={"pane_id": "w1:p4"})
        assert r_no_tok.status_code == 403

        # Cross-origin rejected even with valid token
        r_bad_origin = client.post(
            "/api/jobs/demo/001-bridge/agent/bind",
            json={"pane_id": "w1:p4"},
            headers={"X-Factory-Token": token, "Origin": "https://evil.example"},
        )
        assert r_bad_origin.status_code == 403

        # Prompt rejected before pane is bound
        r_unbound = client.post(
            "/api/jobs/demo/001-bridge/agent/prompt",
            json={"text": "continue"},
            headers={"X-Factory-Token": token},
        )
        assert r_unbound.status_code == 409

        # Bind succeeds with valid CSRF token
        r_bind = client.post(
            "/api/jobs/demo/001-bridge/agent/bind",
            json={"pane_id": "w1:p4"},
            headers={"X-Factory-Token": token},
        )
        assert r_bind.status_code == 200
        assert r_bind.json()["runtime"]["pane_id"] == "w1:p4"

        # Agent status now shows bound
        r_ag = client.get("/api/jobs/demo/001-bridge/agent")
        assert r_ag.status_code == 200
        assert r_ag.json()["binding_mode"] == "bound"
        assert r_ag.json()["agent"]["pane_id"] == "w1:p4"

        # Prompt, keys, and focus succeed and write audit events
        r_prompt = client.post(
            "/api/jobs/demo/001-bridge/agent/prompt",
            json={"text": "Approved, proceed."},
            headers={"X-Factory-Token": token},
        )
        assert r_prompt.status_code == 200

        r_keys = client.post(
            "/api/jobs/demo/001-bridge/agent/keys",
            json={"keys": ["y", "enter"]},
            headers={"X-Factory-Token": token},
        )
        assert r_keys.status_code == 200

        r_focus = client.post(
            "/api/jobs/demo/001-bridge/agent/focus",
            headers={"X-Factory-Token": token},
        )
        assert r_focus.status_code == 200

        events_lines = (repo / "factory" / "events.jsonl").read_text(encoding="utf-8").splitlines()
        event_names = [json.loads(line)["event"] for line in events_lines]
        assert "agent.bound" in event_names
        assert "agent.prompted" in event_names
        assert "agent.keys_sent" in event_names
        assert "agent.focused" in event_names


def test_init_db_adds_runtime_json_column_idempotently(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        """
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            job_key VARCHAR(200) NOT NULL,
            title TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    # Run twice to confirm idempotency
    init_db(engine)

    conn = sqlite3.connect(db_file)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    conn.close()
    assert "runtime_json" in cols
