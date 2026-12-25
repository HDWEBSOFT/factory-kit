"""Tests for multi-runtime LLM token usage tracking, pricing, hooks, DB ingest, and API."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from factory_kit.cli.parser import main as cli_main
from factory_kit.cli.setup_cmds import _merge_usage_hooks
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import ingest_all
from factory_kit.server import create_app
from factory_kit.token_usage.claude import encode_claude_project_dir, parse_claude_transcript
from factory_kit.token_usage.codex import parse_codex_rollout
from factory_kit.token_usage.hooks import process_usage_hook_payload
from factory_kit.token_usage.pi import encode_pi_session_dir, parse_pi_session
from factory_kit.token_usage.pricing import estimate_cost_usd
from factory_kit.token_usage.store import collect_for_job


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def test_pricing_builtin_override_reported_and_unpriced():
    # Built-in Claude Opus 5.6 ($5/M in, $6.25/M cw, $0.50/M cr, $25/M out)
    cost, src = estimate_cost_usd(
        model="claude-opus-5-6",
        input_tokens=1_000_000,
        cache_write_tokens=1_000_000,
        cache_read_tokens=1_000_000,
        output_tokens=1_000_000,
    )
    assert src == "builtin"
    assert cost == 36.75

    # Provider-reported cost (e.g. Pi) takes precedence over built-in when no override
    cost_rep, src_rep = estimate_cost_usd(
        model="gpt-6.1-sol",
        input_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        output_tokens=100,
        reported_cost_usd=0.123456,
    )
    assert src_rep == "reported"
    assert cost_rep == 0.123456

    # Explicit config override beats both reported and built-in
    cost_ov, src_ov = estimate_cost_usd(
        model="gpt-6.1-sol",
        input_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        output_tokens=0,
        reported_cost_usd=0.5,
        overrides={"gpt-6.1": {"input": 10.0, "output": 20.0}},
    )
    assert src_ov == "override"
    assert cost_ov == 10.0

    # Unknown model without reported cost
    cost_u, src_u = estimate_cost_usd(
        model="totally-custom-local-model",
        input_tokens=5000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        output_tokens=500,
    )
    assert src_u == "unpriced"
    assert cost_u == 0.0


def test_claude_parser_dedupes_streamed_chunks(tmp_path: Path):
    transcript = _write_jsonl(
        tmp_path / "sess-1.jsonl",
        [
            {
                "type": "assistant",
                "sessionId": "sess-1",
                "requestId": "req-1",
                "timestamp": "2026-12-25T10:00:01Z",
                "message": {
                    "id": "msg-1",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {
                        "input_tokens": 100,
                        "cache_creation_input_tokens": 2000,
                        "cache_read_input_tokens": 10000,
                        "output_tokens": 50,
                    },
                },
            },
            # Second streamed chunk for same message.id with final output_tokens
            {
                "type": "assistant",
                "sessionId": "sess-1",
                "requestId": "req-1",
                "timestamp": "2026-12-25T10:00:03Z",
                "message": {
                    "id": "msg-1",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {
                        "input_tokens": 100,
                        "cache_creation_input_tokens": 2000,
                        "cache_read_input_tokens": 10000,
                        "output_tokens": 420,
                    },
                },
            },
            # Synthetic entry should be ignored
            {
                "type": "assistant",
                "sessionId": "sess-1",
                "timestamp": "2026-12-25T10:00:04Z",
                "message": {
                    "id": "msg-syn",
                    "role": "assistant",
                    "model": "<synthetic>",
                    "usage": {"input_tokens": 999, "output_tokens": 999},
                },
            },
        ],
    )

    turns = parse_claude_transcript(transcript)
    assert len(turns) == 1
    assert turns[0].model == "claude-opus-5-6"
    assert turns[0].input_tokens == 100
    assert turns[0].cache_write_tokens == 2000
    assert turns[0].cache_read_tokens == 10000
    assert turns[0].output_tokens == 420


def test_codex_parser_diffs_cumulative_totals_and_splits_cached_input(tmp_path: Path):
    rollout = _write_jsonl(
        tmp_path / "rollout-2026-12-25.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "cx-1", "cwd": "/tmp/wt"}},
            {"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
            {
                "type": "event_msg",
                "timestamp": "2026-12-25T10:01:00Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 10000,
                            "cached_input_tokens": 3000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 500,
                            "reasoning_output_tokens": 120,
                        }
                    },
                },
            },
            # Duplicate ping with identical total_token_usage must be ignored
            {
                "type": "event_msg",
                "timestamp": "2026-12-25T10:01:02Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 10000,
                            "cached_input_tokens": 3000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 500,
                            "reasoning_output_tokens": 120,
                        }
                    },
                },
            },
            # Second turn on a different model
            {"type": "turn_context", "payload": {"model": "gpt-6.2-astra"}},
            {
                "type": "event_msg",
                "timestamp": "2026-12-25T10:02:00Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 15000,
                            "cached_input_tokens": 6000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 800,
                            "reasoning_output_tokens": 200,
                        }
                    },
                },
            },
        ],
    )

    turns = parse_codex_rollout(rollout)
    assert len(turns) == 2
    assert turns[0].model == "gpt-6.2-sol"
    # Uncached input = 10000 - 3000 = 7000; cache_read = 3000
    assert turns[0].input_tokens == 7000
    assert turns[0].cache_read_tokens == 3000
    assert turns[0].output_tokens == 500
    assert turns[0].reasoning_tokens == 120

    assert turns[1].model == "gpt-6.2-astra"
    # Delta input = 5000, delta cached = 3000 -> uncached = 2000
    assert turns[1].input_tokens == 2000
    assert turns[1].cache_read_tokens == 3000
    assert turns[1].output_tokens == 300


def test_pi_parser_extracts_usage_and_reported_cost(tmp_path: Path):
    pi_file = _write_jsonl(
        tmp_path / "2026-12-25_sess.jsonl",
        [
            {
                "type": "message",
                "id": "m1",
                "timestamp": "2026-12-25T10:05:00Z",
                "message": {
                    "role": "assistant",
                    "model": "gpt-6.1-sol",
                    "provider": "hdwebsoft-proxy",
                    "usage": {
                        "input": 32000,
                        "output": 200,
                        "cacheRead": 4000,
                        "cacheWrite": 0,
                        "reasoning": 50,
                        "cost": {"total": 0.168},
                    },
                },
            },
            # Duplicate entry id overwrites cleanly
            {
                "type": "message",
                "id": "m1",
                "timestamp": "2026-12-25T10:05:00Z",
                "message": {
                    "role": "assistant",
                    "model": "gpt-6.1-sol",
                    "provider": "hdwebsoft-proxy",
                    "usage": {
                        "input": 32000,
                        "output": 200,
                        "cacheRead": 4000,
                        "cacheWrite": 0,
                        "reasoning": 50,
                        "cost": {"total": 0.168},
                    },
                },
            },
        ],
    )

    turns = parse_pi_session(pi_file)
    assert len(turns) == 1
    assert turns[0].runtime == "pi"
    assert turns[0].model == "gpt-6.1-sol"
    assert turns[0].input_tokens == 32000
    assert turns[0].cache_read_tokens == 4000
    assert turns[0].output_tokens == 200
    assert turns[0].reported_cost_usd == 0.168


def test_collect_for_job_combines_all_three_runtimes_idempotently(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk_home"))
    repo = tmp_path / "demo-repo"
    wt = repo / ".worktrees" / "001-demo-feature"
    wt.mkdir(parents=True)
    job_dir = repo / "factory" / "jobs" / "001-demo-feature"
    job_dir.mkdir(parents=True)
    (repo / "factory" / "board.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "001-demo-feature",
                        "title": "Demo feature",
                        "stage": "review",
                        "round": 1,
                        "worktree": ".worktrees/001-demo-feature",
                        "started_at": "2026-12-25T09:50:00Z",
                        "updated": "2026-12-25T10:30:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # 1. Claude subagent transcript under repo root mentioning the job
    claude_root = tmp_path / "claude_projects"
    claude_proj = claude_root / encode_claude_project_dir(repo)
    _write_jsonl(
        claude_proj / "main-sess" / "subagents" / "agent-spec1.jsonl",
        [
            {
                "type": "user",
                "cwd": str(repo),
                "sessionId": "main-sess",
                "agentId": "spec1",
                "message": {"role": "user", "content": "Write factory/jobs/001-demo-feature/spec.md"},
            },
            {
                "type": "assistant",
                "cwd": str(repo),
                "sessionId": "main-sess",
                "agentId": "spec1",
                "timestamp": "2026-12-25T09:55:00Z",
                "message": {
                    "id": "m-claude-1",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_creation_input_tokens": 5000,
                        "cache_read_input_tokens": 20000,
                        "output_tokens": 1000,
                    },
                },
            },
        ],
    )

    # 2. Codex rollout in the job's worktree
    codex_root = tmp_path / "codex_sessions"
    _write_jsonl(
        codex_root / "2026" / "12" / "25" / "rollout-1.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "cx-wt-1", "cwd": str(wt)}},
            {"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
            {
                "type": "event_msg",
                "timestamp": "2026-12-25T10:05:00Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 12000,
                            "cached_input_tokens": 2000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 1000,
                            "reasoning_output_tokens": 0,
                        }
                    },
                },
            },
        ],
    )

    # 3. Pi session in the job's worktree
    pi_root = tmp_path / "pi_sessions"
    _write_jsonl(
        pi_root / encode_pi_session_dir(wt) / "2026-12-25_pi1.jsonl",
        [
            {
                "type": "message",
                "id": "pi-m1",
                "timestamp": "2026-12-25T10:15:00Z",
                "message": {
                    "role": "assistant",
                    "model": "deepseek-v4-1-flash",
                    "provider": "hdwebsoft-proxy",
                    "usage": {
                        "input": 20000,
                        "output": 2000,
                        "cacheRead": 5000,
                        "cacheWrite": 0,
                        "cost": {"total": 0.01},
                    },
                },
            }
        ],
    )

    first = collect_for_job(
        repo,
        "001-demo-feature",
        claude_projects_dir=claude_root,
        codex_sessions_dir=codex_root,
        pi_sessions_dir=pi_root,
    )
    second = collect_for_job(
        repo,
        "001-demo-feature",
        claude_projects_dir=claude_root,
        codex_sessions_dir=codex_root,
        pi_sessions_dir=pi_root,
    )

    assert first["summary"]["total_tokens"] == second["summary"]["total_tokens"]
    assert first["summary"]["estimated_cost_usd"] == second["summary"]["estimated_cost_usd"]
    assert set(first["summary"]["runtimes"]) == {"claude", "codex", "pi"}
    assert set(first["summary"]["models"]) == {"claude-opus-5-6", "gpt-6.2-sol", "deepseek-v4-1-flash"}
    # Claude: 1000 + 5000 + 20000 + 1000 = 27000
    # Codex:  10000 + 2000 + 1000 = 13000
    # Pi:     20000 + 5000 + 2000 = 27000
    assert first["summary"]["total_tokens"] == 67000
    assert first["summary"]["estimated_cost_usd"] > 0


def test_usage_hook_ingest_api_and_cli_end_to_end(tmp_path: Path, monkeypatch, capsys):
    fk_home = tmp_path / "fk_home"
    monkeypatch.setenv("FACTORY_KIT_HOME", str(fk_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty_claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty_codex"))
    monkeypatch.setenv("PI_AGENT_DIR", str(tmp_path / "empty_pi"))
    repo = tmp_path / "myproj"
    repo.mkdir()
    (repo / ".git").mkdir()

    assert cli_main(["init", str(repo), "--slug", "myproj", "--name", "MyProj"]) == 0
    capsys.readouterr()
    assert (
        cli_main(
            [
                "--root",
                str(repo),
                "init-job",
                "--slug",
                "add-billing",
                "--title",
                "Add billing metrics",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # Simulate Claude SubagentStop hook for factory-builder
    sub_transcript = _write_jsonl(
        tmp_path / "agent-builder.jsonl",
        [
            {
                "type": "user",
                "cwd": str(repo),
                "sessionId": "s-100",
                "agentId": "b-1",
                "message": {"role": "user", "content": "Implement factory/jobs/001-add-billing/build.md round 1"},
            },
            {
                "type": "assistant",
                "cwd": str(repo),
                "sessionId": "s-100",
                "agentId": "b-1",
                "timestamp": "2026-12-25T11:00:00Z",
                "message": {
                    "id": "m-b1",
                    "role": "assistant",
                    "model": "claude-sonnet-5-6",
                    "usage": {
                        "input_tokens": 50000,
                        "cache_creation_input_tokens": 10000,
                        "cache_read_input_tokens": 100000,
                        "output_tokens": 5000,
                    },
                },
            },
        ],
    )
    hook_res = process_usage_hook_payload(
        {
            "cwd": str(repo),
            "session_id": "s-100",
            "agent_type": "factory-builder",
            "agent_transcript_path": str(sub_transcript),
        }
    )
    assert hook_res["recorded"] is True
    assert hook_res["job_id"] == "001-add-billing"
    assert hook_res["role"] == "builder"
    assert hook_res["round"] == 1
    assert hook_res["total_tokens"] == 165000

    # Verify DB ingest + API responses
    db_url = f"sqlite:///{(fk_home / 'factory.db').as_posix()}"
    engine = create_db_engine(db_url)
    init_db(engine)
    with session_scope(engine) as session:
        ingest_all(session)

    app = create_app(database_url=db_url, watch=False, csrf_token="tok-123")
    client = TestClient(app)

    jobs_resp = client.get("/api/jobs").json()
    assert len(jobs_resp["jobs"]) == 1
    job_item = jobs_resp["jobs"][0]
    assert job_item["usage"]["total_tokens"] == 165000
    assert job_item["usage"]["estimated_cost_usd"] > 0
    assert job_item["usage"]["models"] == ["claude-sonnet-5-6"]

    detail_resp = client.get("/api/jobs/myproj/001-add-billing").json()
    assert "usage.json" not in detail_resp["artifacts"]
    assert detail_resp["usage_detail"]["total_tokens"] == 165000
    assert detail_resp["usage_detail"]["by_role"][0]["role"] == "builder"
    assert detail_resp["usage_detail"]["by_model"][0]["model"] == "claude-sonnet-5-6"

    stats_resp = client.get("/api/stats").json()
    assert stats_resp["usage"]["tracked_jobs"] == 1
    assert stats_resp["usage"]["total_tokens"] == 165000
    assert stats_resp["by_project"][0]["total_tokens"] == 165000

    # Sync endpoint requires CSRF and succeeds with token
    sync_resp = client.post(
        "/api/jobs/myproj/001-add-billing/usage/sync",
        headers={"X-Factory-Token": "tok-123"},
    )
    assert sync_resp.status_code == 200
    assert sync_resp.json()["total_tokens"] == 165000

    # CLI `usage` and `stats --json`
    assert cli_main(["usage", "--json"]) == 0
    usage_out = json.loads(capsys.readouterr().out)
    assert usage_out["total_tokens"] == 165000
    assert usage_out["by_model"][0]["model"] == "claude-sonnet-5-6"

    assert cli_main(["--root", str(repo), "usage", "001-add-billing", "--json"]) == 0
    job_usage_out = json.loads(capsys.readouterr().out)
    assert job_usage_out["job_id"] == "001-add-billing"
    assert job_usage_out["total_tokens"] == 165000

    assert cli_main(["stats", "--json"]) == 0
    stats_cli = json.loads(capsys.readouterr().out)
    assert stats_cli["usage"]["total_tokens"] == 165000
    assert stats_cli["jobs"][0]["usage"]["total_tokens"] == 165000


def test_merge_usage_hooks_is_idempotent():
    settings: dict = {}
    settings, added1 = _merge_usage_hooks(settings, "factory-kit usage-hook --runtime claude")
    assert added1 is True
    assert "SubagentStop" in settings["hooks"]
    assert "Stop" in settings["hooks"]

    settings, added2 = _merge_usage_hooks(settings, "factory-kit usage-hook --runtime claude")
    assert added2 is False
    assert len(settings["hooks"]["SubagentStop"]) == 1
    assert len(settings["hooks"]["Stop"]) == 1
