"""Tests for SQLite ingestor, FastAPI REST/SSE API, artifact confinement, and guard hook."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from factory_kit import cli
from factory_kit.config import register_project_in_config
from factory_kit.guard import evaluate_payload, run_guard_stdin
from factory_kit.server import create_app


def _seed_repo(root: Path, slug: str, jobs: list[dict], events: list[dict]) -> None:
    fdir = root / "factory"
    fdir.mkdir(parents=True, exist_ok=True)
    (fdir / "config.json").write_text(
        json.dumps({"project": {"slug": slug, "name": slug.upper(), "stack": "generic", "forge": "manual"}}),
        encoding="utf-8",
    )
    (fdir / "board.json").write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
    (fdir / "events.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events),
        encoding="utf-8",
    )


def test_ingest_idempotency_and_api_check_mutations(tmp_path: Path, monkeypatch) -> None:
    home_dir = tmp_path / "fk-home"
    monkeypatch.setenv("FACTORY_KIT_HOME", str(home_dir))

    repo_a = tmp_path / "repo-a"
    _seed_repo(
        repo_a,
        "alpha",
        jobs=[
            {
                "id": "001-auth-fix",
                "title": "Fix auth",
                "stage": "pr-open",
                "round": 1,
                "decision": "APPROVE",
                "stage_durations": {"spec": 60, "build": 120, "pr-open": 300},
                "checks": [
                    {"ac": "AC1", "text": "Verify browser login", "how": "open /login", "status": "open"},
                ],
                "reviews": {"principal": "PASS"},
                "history": [{"round": 1, "reviews": {"principal": "PASS"}, "head_sha": "abc123"}],
            }
        ],
        events=[
            {"ts": "2026-12-17T01:00:00Z", "project": "alpha", "job_id": "001-auth-fix", "event": "job.created", "data": {}},
            {
                "ts": "2026-12-17T01:03:00Z",
                "project": "alpha",
                "job_id": "001-auth-fix",
                "event": "risk_gate.decided",
                "data": {"decision": "ESCALATE", "triggers": ["Touches auth paths: a.py"]},
            },
        ],
    )
    job_dir = repo_a / "factory" / "jobs" / "001-auth-fix"
    job_dir.mkdir(parents=True)
    (job_dir / "spec.md").write_text("# Spec\n", encoding="utf-8")
    (repo_a / "secret.txt").write_text("TOP_SECRET\n", encoding="utf-8")

    register_project_in_config(
        {
            "slug": "alpha",
            "name": "Alpha",
            "root_path": str(repo_a),
            "stack": "generic",
            "forge": "manual",
            "base_branch": "origin/main",
        }
    )

    app = create_app(watch=False)
    with TestClient(app) as client:
        # Re-ingest should remain idempotent (no duplicate events)
        assert client.post("/api/projects/alpha/ingest").status_code == 200
        assert client.post("/api/projects/alpha/ingest").status_code == 200

        jobs_resp = client.get("/api/jobs").json()
        assert jobs_resp["total"] == 1
        assert jobs_resp["jobs"][0]["active_seconds"] == 180
        assert jobs_resp["jobs"][0]["wait_seconds"] == 300

        detail = client.get("/api/jobs/alpha/001-auth-fix").json()
        assert len(detail["events"]) == 2
        assert "spec.md" in detail["artifacts"]

        art = client.get("/api/jobs/alpha/001-auth-fix/artifacts/spec.md")
        assert art.status_code == 200
        assert "# Spec" in art.json()["content"]

        # Path traversal must be rejected
        bad = client.get("/api/jobs/alpha/001-auth-fix/artifacts/..%2F..%2F..%2Fsecret.txt")
        assert bad.status_code in (400, 403, 404)

        # Mutate check via API updates both DB and repo board.json
        v_resp = client.post("/api/checks/alpha/001-auth-fix/AC1/verify", json={"note": "Looks good"})
        assert v_resp.status_code == 200
        assert v_resp.json()["open_remaining"] == 0

        board_disk = json.loads((repo_a / "factory" / "board.json").read_text(encoding="utf-8"))
        assert board_disk["jobs"][0]["checks"][0]["status"] == "verified"

        stats = client.get("/api/stats").json()
        assert stats["total_jobs"] == 1
        assert stats["escalation_triggers"][0]["trigger"] == "Touches auth paths"

    # CLI register read-only smoke test on repo without modifying its board.json
    assert cli.main(["stats", "--json"]) == 0


def test_guard_noops_outside_factory_and_blocks_inside(tmp_path: Path) -> None:
    outside = tmp_path / "plain-repo"
    outside.mkdir()
    code_out, _ = evaluate_payload(
        {"tool_name": "Bash", "cwd": str(outside), "tool_input": {"command": "git push origin main"}}
    )
    assert code_out == 0

    inside = tmp_path / "factory-repo"
    (inside / "factory").mkdir(parents=True)
    (inside / "factory" / "board.json").write_text('{"jobs": []}', encoding="utf-8")

    code_push, _ = evaluate_payload(
        {"tool_name": "Bash", "cwd": str(inside), "tool_input": {"command": "git push origin dev"}}
    )
    assert code_push == 2

    # Pushing main/dev in an unrelated non-factory repo via -C is allowed even when cwd is a factory repo
    (outside / ".git").mkdir()
    code_other_push, _ = evaluate_payload(
        {"tool_name": "Bash", "cwd": str(inside), "tool_input": {"command": f"git -C {outside} push origin main"}}
    )
    assert code_other_push == 0

    # Pushing dev/main from a factory worktree via -C is still blocked
    wt = inside / ".worktrees" / "001-job"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: ../../.git/worktrees/001-job\n", encoding="utf-8")
    code_wt_push, _ = evaluate_payload(
        {"tool_name": "Bash", "cwd": str(inside), "tool_input": {"command": f"git -C {wt} push origin dev"}}
    )
    assert code_wt_push == 2

    code_board, _ = evaluate_payload(
        {"tool_name": "Write", "cwd": str(inside), "tool_input": {"file_path": str(inside / "factory" / "board.json")}}
    )
    assert code_board == 2

    code_ro, _ = evaluate_payload(
        {
            "tool_name": "Write",
            "cwd": str(inside),
            "agent_type": "factory-principal",
            "tool_input": {"file_path": str(inside / "src" / "app.py")},
        }
    )
    assert code_ro == 2


def test_guard_antigravity_camelcase_stdout_json(tmp_path: Path, monkeypatch, capsys) -> None:
    import io

    inside = tmp_path / "factory-repo"
    (inside / "factory").mkdir(parents=True)
    (inside / "factory" / "board.json").write_text('{"jobs": []}', encoding="utf-8")

    for payload_obj in (
        {
            "cwd": str(inside),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin dev"}},
        },
        {
            "cwd": str(inside),
            "toolCall": {"name": "write_file", "args": {"Path": str(inside / "factory" / "board.json")}},
        },
        {
            "cwd": str(inside),
            "toolCall": {"name": "read_file", "args": {"Path": str(inside / "factory" / "sessions" / "admin.storage.json")}},
        },
    ):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload_obj)))
        rc = run_guard_stdin(runtime="antigravity")
        assert rc == 0
        out = json.loads(capsys.readouterr().out.strip())
        assert out["decision"] == "deny"
        assert out["reason"]

    # Safe command inside factory-repo returns {} with exit 0
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "cwd": str(inside),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
                }
            )
        ),
    )
    assert run_guard_stdin(runtime="antigravity") == 0
    assert json.loads(capsys.readouterr().out.strip()) == {}


def test_api_exclude_projects_filters_jobs_checks_and_stats(tmp_path: Path, monkeypatch) -> None:
    home_dir = tmp_path / "fk-home"
    monkeypatch.setenv("FACTORY_KIT_HOME", str(home_dir))

    repo_a = tmp_path / "repo-a"
    _seed_repo(
        repo_a,
        "alpha",
        jobs=[
            {
                "id": "001-alpha-task",
                "title": "Alpha task",
                "stage": "pr-open",
                "round": 1,
                "decision": "APPROVE",
                "checks": [
                    {"ac": "AC1", "text": "Alpha open check", "how": "check alpha", "status": "open"},
                ],
                "reviews": {"principal": "PASS"},
            }
        ],
        events=[
            {
                "ts": "2026-12-17T01:00:00Z",
                "project": "alpha",
                "job_id": "001-alpha-task",
                "event": "risk_gate.decided",
                "data": {"decision": "ESCALATE", "triggers": ["Alpha trigger: detail"]},
            }
        ],
    )

    repo_b = tmp_path / "repo-b"
    _seed_repo(
        repo_b,
        "beta",
        jobs=[
            {
                "id": "001-beta-task",
                "title": "Beta secret task",
                "stage": "merged",
                "round": 1,
                "decision": "ESCALATE",
                "checks": [
                    {"ac": "AC1", "text": "Beta open check 1", "how": "check beta", "status": "open"},
                    {"ac": "AC2", "text": "Beta open check 2", "how": "check beta 2", "status": "open"},
                ],
                "reviews": {"principal": "PASS"},
            }
        ],
        events=[
            {
                "ts": "2026-12-17T02:00:00Z",
                "project": "beta",
                "job_id": "001-beta-task",
                "event": "risk_gate.decided",
                "data": {"decision": "ESCALATE", "triggers": ["Beta secret trigger: secret.py"]},
            }
        ],
    )

    register_project_in_config(
        {
            "slug": "alpha",
            "name": "Alpha",
            "root_path": str(repo_a),
            "stack": "generic",
            "forge": "manual",
            "base_branch": "origin/main",
        }
    )
    register_project_in_config(
        {
            "slug": "beta",
            "name": "Beta",
            "root_path": str(repo_b),
            "stack": "generic",
            "forge": "manual",
            "base_branch": "origin/main",
        }
    )

    app = create_app(watch=False)
    with TestClient(app) as client:
        jobs_resp = client.get("/api/jobs?exclude=beta").json()
        assert jobs_resp["total"] == 1
        assert [j["project"] for j in jobs_resp["jobs"]] == ["alpha"]

        checks_resp = client.get("/api/checks?exclude=beta").json()
        assert len(checks_resp["checks"]) == 1
        assert checks_resp["checks"][0]["project"] == "alpha"

        stats_excluded = client.get("/api/stats?exclude=beta").json()
        assert stats_excluded["total_jobs"] == 1
        assert stats_excluded["open_checks"] == 1
        assert [p["slug"] for p in stats_excluded["by_project"]] == ["alpha"]
        assert stats_excluded["escalation_triggers"] == [{"trigger": "Alpha trigger", "count": 1}]

        stats_alpha = client.get("/api/stats?project=alpha").json()
        assert stats_alpha["total_jobs"] == 1
        assert stats_alpha["open_checks"] == 1
        assert [p["slug"] for p in stats_alpha["by_project"]] == ["alpha"]
        assert stats_alpha["escalation_triggers"] == [{"trigger": "Alpha trigger", "count": 1}]


def test_job_artifacts_persisted_in_db_and_survive_disk_deletion(tmp_path: Path, monkeypatch) -> None:
    import shutil

    home_dir = tmp_path / "fk-home"
    monkeypatch.setenv("FACTORY_KIT_HOME", str(home_dir))

    repo = tmp_path / "repo-art"
    _seed_repo(
        repo,
        "gamma",
        jobs=[{"id": "001-persisted", "title": "Persist artifacts", "stage": "merged", "round": 1}],
        events=[],
    )
    job_dir = repo / "factory" / "jobs" / "001-persisted"
    (job_dir / "round-1").mkdir(parents=True)
    (job_dir / "spec.md").write_text("# Spec v1\nFull content here.\n", encoding="utf-8")
    (job_dir / "round-1" / "review-principal.md").write_text("Verdict: PASS\n", encoding="utf-8")
    big_log = ("HEAD-LINE\n" + ("A" * 200_000) + "\nMIDDLE\n" + ("B" * 400_000) + "\nTAIL-FAILURE\n")
    (job_dir / "verify.log").write_text(big_log, encoding="utf-8")

    register_project_in_config(
        {
            "slug": "gamma",
            "name": "Gamma",
            "root_path": str(repo),
            "stack": "generic",
            "forge": "manual",
            "base_branch": "origin/main",
        }
    )

    app = create_app(watch=False)
    with TestClient(app) as client:
        # Second ingest with unchanged files should upsert 0 artifacts
        reingest = client.post("/api/projects/gamma/ingest").json()
        assert reingest["artifacts_upserted"] == 0

        # Live disk read returns source=disk and full untruncated log
        live_spec = client.get("/api/jobs/gamma/001-persisted/artifacts/spec.md").json()
        assert live_spec["source"] == "disk"
        assert "Full content here." in live_spec["content"]

        live_log = client.get("/api/jobs/gamma/001-persisted/artifacts/verify.log").json()
        assert live_log["source"] == "disk"
        assert live_log["truncated"] is False
        assert len(live_log["content"]) == len(big_log)

        # Update spec.md on disk -> next ingest updates DB snapshot
        (job_dir / "spec.md").write_text("# Spec v2\nUpdated content.\n", encoding="utf-8")
        reingest2 = client.post("/api/projects/gamma/ingest").json()
        assert reingest2["artifacts_upserted"] == 1

        # Delete entire job artifact directory on disk
        shutil.rmtree(job_dir)
        assert not job_dir.exists()

        # Re-ingest after deletion must NOT wipe persisted DB artifacts
        client.post("/api/projects/gamma/ingest")

        detail = client.get("/api/jobs/gamma/001-persisted").json()
        assert set(detail["artifacts"]) == {"round-1/review-principal.md", "spec.md", "verify.log"}

        db_spec = client.get("/api/jobs/gamma/001-persisted/artifacts/spec.md").json()
        assert db_spec["source"] == "db"
        assert db_spec["truncated"] is False
        assert "# Spec v2" in db_spec["content"]

        db_rev = client.get("/api/jobs/gamma/001-persisted/artifacts/round-1/review-principal.md").json()
        assert db_rev["source"] == "db"
        assert "Verdict: PASS" in db_rev["content"]

        db_log = client.get("/api/jobs/gamma/001-persisted/artifacts/verify.log").json()
        assert db_log["source"] == "db"
        assert db_log["truncated"] is True
        assert "HEAD-LINE" in db_log["content"]
        assert "TAIL-FAILURE" in db_log["content"]
        assert "truncated in DB snapshot" in db_log["content"]

        # SSE log stream also falls back to DB snapshot when disk log is missing
        with client.stream("GET", "/api/jobs/gamma/001-persisted/logs/stream?file=verify.log") as stream_resp:
            assert stream_resp.status_code == 200
            first_event = ""
            for line in stream_resp.iter_lines():
                if line.startswith("data: "):
                    first_event = line[len("data: ") :]
                    break
        parsed_stream = json.loads(first_event)
        assert parsed_stream["source"] == "db"
        assert parsed_stream["truncated"] is True
        assert "HEAD-LINE" in parsed_stream["chunk"]
        assert "TAIL-FAILURE" in parsed_stream["chunk"]

        # Traversal remains blocked even in DB fallback path
        bad = client.get("/api/jobs/gamma/001-persisted/artifacts/..%2Fboard.json")
        assert bad.status_code in (400, 403)

