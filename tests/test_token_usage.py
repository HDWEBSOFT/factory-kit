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
from factory_kit.token_usage.claude import (
    encode_claude_project_dir,
    infer_claude_transcript_meta,
    parse_claude_transcript,
)
from factory_kit.token_usage.codex import parse_codex_rollout
from factory_kit.token_usage.hooks import process_usage_hook_payload
from factory_kit.token_usage.models import UsageRecord
from factory_kit.token_usage.pi import encode_pi_session_dir, parse_pi_session
from factory_kit.token_usage.pricing import estimate_cost_usd
from factory_kit.token_usage.store import collect_for_job, upsert_job_usage_records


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


def test_cross_job_isolation_role_inference_and_v1_rebuild(tmp_path: Path, monkeypatch):
    """Concurrent jobs mentioning sibling job IDs in tool outputs must never cross-contaminate."""
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk_home"))
    repo = tmp_path / "repo"
    (repo / "factory" / "jobs" / "076-job-a").mkdir(parents=True)
    (repo / "factory" / "jobs" / "079-job-b").mkdir(parents=True)
    (repo / "factory" / "board.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "076-job-a",
                        "title": "Job A",
                        "stage": "merged",
                        "round": 1,
                        "worktree": ".worktrees/076-job-a",
                        "started_at": "2026-12-25T16:00:00Z",
                        "updated": "2026-12-25T17:00:00Z",
                    },
                    {
                        "id": "079-job-b",
                        "title": "Job B",
                        "stage": "needs-human",
                        "round": 1,
                        "worktree": ".worktrees/079-job-b",
                        "started_at": "2026-12-25T16:20:00Z",
                        "updated": "2026-12-25T17:05:00Z",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    claude_root = tmp_path / "claude_projects"
    pdir = claude_root / encode_claude_project_dir(repo)

    # Session A belongs to 076-job-a, but its tool_result and an accidental command mention 079-job-b
    _write_jsonl(
        pdir / "sess-a.jsonl",
        [
            {
                "type": "user",
                "cwd": str(repo),
                "sessionId": "sess-a",
                "message": {
                    "role": "user",
                    "content": "<command-name>/factory</command-name><command-args>ready 076-job-a</command-args>",
                },
            },
            {
                "type": "user",
                "cwd": str(repo),
                "sessionId": "sess-a",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "content": "factory/jobs/079-job-b/spec.md"}],
                },
            },
            {
                "type": "assistant",
                "cwd": str(repo),
                "sessionId": "sess-a",
                "timestamp": "2026-12-25T16:30:00Z",
                "message": {
                    "id": "m-a-main",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {"input_tokens": 10, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 5000, "output_tokens": 200},
                },
            },
        ],
    )
    _write_jsonl(
        pdir / "sess-a" / "subagents" / "agent-a-build.jsonl",
        [
            {
                "type": "user",
                "cwd": str(repo),
                "sessionId": "sess-a",
                "agentId": "a-build",
                "message": {"role": "user", "content": "Build factory job 076-job-a, round 1. JOB = factory/jobs/076-job-a"},
            },
            {
                "type": "user",
                "cwd": str(repo),
                "sessionId": "sess-a",
                "agentId": "a-build",
                "message": {"role": "user", "content": [{"type": "tool_result", "content": ".worktrees/079-job-b"}]},
            },
            {
                "type": "assistant",
                "cwd": str(repo),
                "sessionId": "sess-a",
                "agentId": "a-build",
                "timestamp": "2026-12-25T16:35:00Z",
                "message": {
                    "id": "m-a-sub",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {"input_tokens": 20, "cache_creation_input_tokens": 9000, "cache_read_input_tokens": 50000, "output_tokens": 500},
                },
            },
        ],
    )

    # Session B belongs to 079-job-b; spec_writer prompt mentions build.md in instructions but must classify as spec_writer
    _write_jsonl(
        pdir / "sess-b.jsonl",
        [
            {
                "type": "assistant",
                "cwd": str(repo),
                "sessionId": "sess-b",
                "timestamp": "2026-12-25T16:25:00Z",
                "message": {
                    "id": "m-b-main",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {"input_tokens": 5, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 2000, "output_tokens": 100},
                },
            },
        ],
    )
    _write_jsonl(
        pdir / "sess-b" / "subagents" / "agent-b-spec.jsonl",
        [
            {
                "type": "user",
                "cwd": str(repo),
                "sessionId": "sess-b",
                "agentId": "b-spec",
                "message": {
                    "role": "user",
                    "content": "Write the spec for factory job 079-job-b. JOB = factory/jobs/079-job-b. Do not create build.md.",
                },
            },
            {
                "type": "assistant",
                "cwd": str(repo),
                "sessionId": "sess-b",
                "agentId": "b-spec",
                "timestamp": "2026-12-25T16:26:00Z",
                "message": {
                    "id": "m-b-spec",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {"input_tokens": 4, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 3000, "output_tokens": 200},
                },
            },
        ],
    )

    # Seed polluted schema v1 usage.json on 079-job-b to verify automatic clean rebuild to v2
    (repo / "factory" / "jobs" / "079-job-b" / "usage.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "job_id": "079-job-b",
                "records": [
                    {
                        "record_key": "claude|sess-a|a-build|builder|1|claude-opus-5-6",
                        "runtime": "claude",
                        "model": "claude-opus-5-6",
                        "role": "builder",
                        "round": 1,
                        "session_id": "sess-a",
                        "agent_id": "a-build",
                        "input_tokens": 20,
                        "cache_write_tokens": 9000,
                        "cache_read_tokens": 50000,
                        "output_tokens": 500,
                        "total_tokens": 59520,
                        "turn_count": 1,
                        "estimated_cost_usd": 1.0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    res_b = collect_for_job(
        repo,
        "079-job-b",
        claude_projects_dir=claude_root,
        codex_sessions_dir=tmp_path / "no_codex",
        pi_sessions_dir=tmp_path / "no_pi",
    )
    assert res_b["schema_version"] == 2
    sids_b = {r["session_id"] for r in res_b["records"]}
    assert sids_b == {"sess-b"}
    roles_b = {r["role"] for r in res_b["records"]}
    assert roles_b == {"orchestrator", "spec_writer"}
    # sess-b main (2605) + sess-b spec (4204) = 6809; sess-a must be excluded and purged
    assert res_b["summary"]["total_tokens"] == 6809

    res_a = collect_for_job(
        repo,
        "076-job-a",
        claude_projects_dir=claude_root,
        codex_sessions_dir=tmp_path / "no_codex",
        pi_sessions_dir=tmp_path / "no_pi",
    )
    assert {r["session_id"] for r in res_a["records"]} == {"sess-a"}
    assert res_a["summary"]["total_tokens"] == 6210 + 59520


def test_multi_job_main_session_splits_turns_without_double_counting(tmp_path: Path, monkeypatch):
    """A single Claude main session running job 019 then job 020 attributes each turn to exactly one job."""
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk_home"))
    repo = tmp_path / "repo"
    (repo / "factory" / "jobs" / "019-first").mkdir(parents=True)
    (repo / "factory" / "jobs" / "020-second").mkdir(parents=True)
    (repo / "factory" / "board.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {"id": "019-first", "title": "First", "stage": "merged", "round": 1},
                    {"id": "020-second", "title": "Second", "stage": "merged", "round": 1},
                ]
            }
        ),
        encoding="utf-8",
    )

    claude_root = tmp_path / "claude_projects"
    pdir = claude_root / encode_claude_project_dir(repo)
    _write_jsonl(
        pdir / "shared-sess.jsonl",
        [
            # Leading setup turn before job 019 is picked -> attributed to first job (019)
            {
                "type": "assistant",
                "sessionId": "shared-sess",
                "timestamp": "2026-12-25T10:00:00Z",
                "message": {
                    "id": "m0",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                },
            },
            {
                "type": "user",
                "sessionId": "shared-sess",
                "message": {
                    "role": "user",
                    "content": "<command-name>/factory</command-name><command-args>ready 019-first</command-args>",
                },
            },
            {
                "type": "assistant",
                "sessionId": "shared-sess",
                "timestamp": "2026-12-25T10:01:00Z",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {"input_tokens": 1000, "output_tokens": 200},
                },
            },
            {
                "type": "user",
                "sessionId": "shared-sess",
                "message": {
                    "role": "user",
                    "content": "<command-name>/factory</command-name><command-args>ready 020-second</command-args>",
                },
            },
            {
                "type": "assistant",
                "sessionId": "shared-sess",
                "timestamp": "2026-12-25T10:10:00Z",
                "message": {
                    "id": "m2",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {"input_tokens": 3000, "output_tokens": 400},
                },
            },
        ],
    )
    _write_jsonl(
        pdir / "shared-sess" / "subagents" / "agent-19.jsonl",
        [
            {"type": "user", "sessionId": "shared-sess", "agentId": "a19", "message": {"role": "user", "content": "Build factory job 019-first, round 1."}},
            {"type": "assistant", "sessionId": "shared-sess", "agentId": "a19", "message": {"id": "s19", "model": "claude-opus-5-6", "usage": {"input_tokens": 500, "output_tokens": 50}}},
        ],
    )
    _write_jsonl(
        pdir / "shared-sess" / "subagents" / "agent-20.jsonl",
        [
            {"type": "user", "sessionId": "shared-sess", "agentId": "a20", "message": {"role": "user", "content": "Build factory job 020-second, round 1."}},
            {"type": "assistant", "sessionId": "shared-sess", "agentId": "a20", "message": {"id": "s20", "model": "claude-opus-5-6", "usage": {"input_tokens": 700, "output_tokens": 70}}},
        ],
    )

    r19 = collect_for_job(repo, "019-first", claude_projects_dir=claude_root, codex_sessions_dir=tmp_path / "nc", pi_sessions_dir=tmp_path / "np")
    r20 = collect_for_job(repo, "020-second", claude_projects_dir=claude_root, codex_sessions_dir=tmp_path / "nc", pi_sessions_dir=tmp_path / "np")

    # 019 gets m0 (150) + m1 (1200) + a19 (550) = 1900
    assert r19["summary"]["total_tokens"] == 1900
    # 020 gets m2 (3400) + a20 (770) = 4170
    assert r20["summary"]["total_tokens"] == 4170


def test_spec_writer_with_precedent_build_and_round_refs_never_duplicates(tmp_path: Path, monkeypatch):
    """Regression test: spec_writer citing build.md / round-2 in Context must not be duplicated as builder."""
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk_home"))
    repo = tmp_path / "repo"
    (repo / "factory" / "jobs" / "086-erase-originals").mkdir(parents=True)
    (repo / "factory" / "board.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "086-erase-originals",
                        "title": "Erase originals",
                        "stage": "spec-review",
                        "round": 0,
                        "worktree": ".worktrees/086-erase-originals",
                        "started_at": "2026-12-26T21:52:00Z",
                        "updated": "2026-12-26T21:56:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    claude_root = tmp_path / "claude_projects"
    pdir = claude_root / encode_claude_project_dir(repo)
    sub_jsonl = _write_jsonl(
        pdir / "sess-86" / "subagents" / "agent-a906.jsonl",
        [
            {
                "type": "user",
                "cwd": str(repo),
                "sessionId": "sess-86",
                "agentId": "a906",
                "message": {
                    "role": "user",
                    "content": (
                        f"ROOT: {repo}\n"
                        f"JOB: {repo}/factory/jobs/086-erase-originals\n"
                        "Feature request: JOB/feature.md. Write JOB/spec.md.\n\n"
                        "Context (paths relative to ROOT/factory):\n"
                        "- Closest precedent: jobs/080-old (spec.md, build.md, round-1/review-security.md).\n"
                        "- Evidence: jobs/074-old/round-2/verify-attempt-2.md."
                    ),
                },
            },
            {
                "type": "assistant",
                "cwd": str(repo),
                "sessionId": "sess-86",
                "agentId": "a906",
                "timestamp": "2026-12-26T21:54:00Z",
                "message": {
                    "id": "m-spec-1",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "usage": {
                        "input_tokens": 16,
                        "cache_creation_input_tokens": 10000,
                        "cache_read_input_tokens": 50000,
                        "output_tokens": 2000,
                    },
                },
            },
        ],
    )
    # Claude Code writes sibling agent-<id>.meta.json with exact agentType
    sub_jsonl.with_suffix(".meta.json").write_text(
        json.dumps({"agentType": "factory-spec-writer", "description": "Write spec for job 086"}),
        encoding="utf-8",
    )

    # 1. SubagentStop hook fires first
    hook_res = process_usage_hook_payload(
        {
            "cwd": str(repo),
            "session_id": "sess-86",
            "agent_type": "factory-spec-writer",
            "agent_transcript_path": str(sub_jsonl),
        }
    )
    assert hook_res["recorded"] is True
    assert hook_res["role"] == "spec_writer"
    assert hook_res["round"] == 0
    assert hook_res["total_tokens"] == 62016

    # 2. Transition to spec-review runs collect_for_job() -> must stay 1 record, spec_writer R0
    collected = collect_for_job(
        repo,
        "086-erase-originals",
        claude_projects_dir=claude_root,
        codex_sessions_dir=tmp_path / "nc",
        pi_sessions_dir=tmp_path / "np",
    )
    assert len(collected["records"]) == 1
    assert collected["records"][0]["role"] == "spec_writer"
    assert collected["records"][0]["round"] == 0
    assert collected["summary"]["total_tokens"] == 62016
    assert [r["role"] for r in collected["summary"]["by_role"]] == ["spec_writer"]


def test_prompt_fallback_without_meta_json_prioritizes_deliverable_and_own_round(tmp_path: Path):
    """Even without sibling .meta.json, prompt directives beat precedent paths in Context/Background."""
    spec_path = _write_jsonl(
        tmp_path / "agent-spec.jsonl",
        [
            {
                "type": "user",
                "sessionId": "s1",
                "agentId": "a-spec",
                "message": {
                    "role": "user",
                    "content": (
                        "ROOT: /repo\n"
                        "JOB: /repo/factory/jobs/087-flaky-tests\n"
                        "Feature request: JOB/feature.md. Write JOB/spec.md.\n\n"
                        "Context:\n"
                        "- Evidence: jobs/074-node/build.md and jobs/074-node/round-2/verify-attempt-2.md.\n"
                        "- Precedent: jobs/083-wallet/round-1/review-security.md."
                    ),
                },
            }
        ],
    )
    spec_meta = infer_claude_transcript_meta(spec_path, known_jobs={"087-flaky-tests", "074-node", "083-wallet"})
    assert spec_meta["owner_job_id"] == "087-flaky-tests"
    assert spec_meta["inferred_role"] == "spec_writer"
    assert spec_meta["inferred_round"] == 0

    builder_r2_path = _write_jsonl(
        tmp_path / "agent-builder-r2.jsonl",
        [
            {
                "type": "user",
                "sessionId": "s1",
                "agentId": "a-b2",
                "message": {
                    "role": "user",
                    "content": (
                        "ROOT = /repo\n"
                        "JOB = /repo/factory/jobs/085-wallet-limits\n"
                        "Round 2 (owner rework).\n"
                        "Background: JOB/round-1/review-security.md S1 and S2, JOB/spec.md, JOB/build.md.\n"
                        "Update JOB/build.md for round 2."
                    ),
                },
            }
        ],
    )
    b2_meta = infer_claude_transcript_meta(builder_r2_path, known_jobs={"085-wallet-limits"})
    assert b2_meta["owner_job_id"] == "085-wallet-limits"
    assert b2_meta["inferred_role"] == "builder"
    assert b2_meta["inferred_round"] == 2

    sec_r2_path = _write_jsonl(
        tmp_path / "agent-sec-r2.jsonl",
        [
            {
                "type": "user",
                "sessionId": "s1",
                "agentId": "a-sec2",
                "message": {
                    "role": "user",
                    "content": (
                        "ROOT: /repo\n"
                        "JOB: /repo/factory/jobs/085-wallet-limits\n"
                        "Write factory/jobs/085-wallet-limits/round-2/review-security.md.\n"
                        "Precedent: jobs/083-old/round-1/review-security.md."
                    ),
                },
            }
        ],
    )
    sec_meta = infer_claude_transcript_meta(sec_r2_path, known_jobs={"085-wallet-limits", "083-old"})
    assert sec_meta["owner_job_id"] == "085-wallet-limits"
    assert sec_meta["inferred_role"] == "security"
    assert sec_meta["inferred_round"] == 2


def test_upsert_deduplicates_execution_identity_self_heals_and_keeps_codex_round(tmp_path: Path, monkeypatch):
    """One (runtime, session_id, agent_id, model) never double-counts across roles or rounds."""
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk_home"))
    repo = tmp_path / "repo"
    wt = repo / ".worktrees" / "090-dedup"
    wt.mkdir(parents=True)
    job_dir = repo / "factory" / "jobs" / "090-dedup"
    job_dir.mkdir(parents=True)
    (repo / "factory" / "board.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "090-dedup",
                        "title": "Dedup test",
                        "stage": "review",
                        "round": 1,
                        "worktree": ".worktrees/090-dedup",
                        "started_at": "2026-12-26T20:00:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # Seed a pre-existing stale duplicate (builder + spec_writer for the same agent_id)
    (job_dir / "usage.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "job_id": "090-dedup",
                "records": [
                    {
                        "record_key": "claude|sess-1|a906|builder|0|claude-opus-5-6",
                        "runtime": "claude",
                        "model": "claude-opus-5-6",
                        "provider": "anthropic",
                        "role": "builder",
                        "round": 0,
                        "session_id": "sess-1",
                        "agent_id": "a906",
                        "input_tokens": 1000,
                        "output_tokens": 500,
                        "total_tokens": 1500,
                        "turn_count": 2,
                        "estimated_cost_usd": 0.02,
                    },
                    {
                        "record_key": "claude|sess-1|a906|spec_writer|0|claude-opus-5-6",
                        "runtime": "claude",
                        "model": "claude-opus-5-6",
                        "provider": "anthropic",
                        "role": "spec_writer",
                        "round": 0,
                        "session_id": "sess-1",
                        "agent_id": "a906",
                        "input_tokens": 1000,
                        "output_tokens": 500,
                        "total_tokens": 1500,
                        "turn_count": 2,
                        "estimated_cost_usd": 0.02,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    # 1. Re-upserting the true spec_writer record self-heals and drops the phantom builder record
    healed = upsert_job_usage_records(
        repo,
        "090-dedup",
        [
            UsageRecord(
                record_key="claude|sess-1|a906|spec_writer|0|claude-opus-5-6",
                runtime="claude",
                model="claude-opus-5-6",
                provider="anthropic",
                role="spec_writer",
                round=0,
                session_id="sess-1",
                agent_id="a906",
                input_tokens=1000,
                output_tokens=500,
                turn_count=2,
                estimated_cost_usd=0.02,
            )
        ],
    )
    assert len(healed["records"]) == 1
    assert healed["records"][0]["role"] == "spec_writer"
    assert healed["summary"]["total_tokens"] == 1500

    # 2. A heuristic mismatch for the same agent_id must NOT create a duplicate or clobber spec_writer
    after_mismatch = upsert_job_usage_records(
        repo,
        "090-dedup",
        [
            UsageRecord(
                record_key="claude|sess-1|a906|security|1|claude-opus-5-6",
                runtime="claude",
                model="claude-opus-5-6",
                provider="anthropic",
                role="security",
                round=1,
                session_id="sess-1",
                agent_id="a906",
                input_tokens=1000,
                output_tokens=500,
                turn_count=2,
                estimated_cost_usd=0.02,
            )
        ],
        prefer_new_metadata=False,
    )
    assert len(after_mismatch["records"]) == 1
    assert after_mismatch["records"][0]["role"] == "spec_writer"
    assert after_mismatch["records"][0]["round"] == 0

    # 3. Codex worktree session scanned at round 1 then again after job moves to round 2 stays 1 record (R1)
    codex_root = tmp_path / "codex_sessions"
    _write_jsonl(
        codex_root / "2026" / "12" / "26" / "rollout-90.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "cx-90", "cwd": str(wt)}},
            {"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
            {
                "type": "event_msg",
                "timestamp": "2026-12-26T20:10:00Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 5000,
                            "cached_input_tokens": 1000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 400,
                            "reasoning_output_tokens": 0,
                        }
                    },
                },
            },
        ],
    )
    r1 = collect_for_job(
        repo,
        "090-dedup",
        claude_projects_dir=tmp_path / "nc",
        codex_sessions_dir=codex_root,
        pi_sessions_dir=tmp_path / "np",
    )
    codex_recs_r1 = [r for r in r1["records"] if r["runtime"] == "codex"]
    assert len(codex_recs_r1) == 1
    assert codex_recs_r1[0]["round"] == 1
    assert codex_recs_r1[0]["total_tokens"] == 5400

    # Advance board to round 2 and re-collect
    (repo / "factory" / "board.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "090-dedup",
                        "title": "Dedup test",
                        "stage": "review",
                        "round": 2,
                        "worktree": ".worktrees/090-dedup",
                        "started_at": "2026-12-26T20:00:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    r2 = collect_for_job(
        repo,
        "090-dedup",
        claude_projects_dir=tmp_path / "nc",
        codex_sessions_dir=codex_root,
        pi_sessions_dir=tmp_path / "np",
    )
    codex_recs_r2 = [r for r in r2["records"] if r["runtime"] == "codex"]
    assert len(codex_recs_r2) == 1
    assert codex_recs_r2[0]["round"] == 1
    assert codex_recs_r2[0]["total_tokens"] == 5400
