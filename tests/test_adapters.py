"""Tests for verification parsers, timeout process-group killing, and forge PR sync."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from factory_kit.adapters.forge import apply_pr_sync_state
from factory_kit.adapters.verify import (
    _build_vitest_cmd,
    _detect_py_ts_components,
    _inject_vitest_workers,
    _prepare_frontend_node_modules,
    _resolve_capped_workers,
    parse_pytest_results,
    parse_trx_results,
    parse_vitest_json,
    run_cmd,
    terminate_stale_verify,
)
from factory_kit.ingest import RepoBoardStore


def test_parsers_and_timeout(tmp_path: Path) -> None:
    fe = tmp_path / "frontend"
    fe.mkdir()
    vj = tmp_path / "vitest.json"
    vj.write_text(
        json.dumps(
            {
                "success": False,
                "numPassedTests": 3,
                "numFailedTests": 1,
                "numPendingTests": 0,
                "testResults": [
                    {
                        "name": str(fe / "src" / "A.test.tsx"),
                        "status": "failed",
                        "assertionResults": [
                            {"status": "failed", "ancestorTitles": ["Suite"], "title": "fails cleanly"}
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    vp = parse_vitest_json(vj, fe)
    assert vp["passed"] == 3
    assert vp["failed"] == 1
    assert vp["failed_ids"] == ["src/A.test.tsx > Suite > fails cleanly"]

    jx = tmp_path / "junit.xml"
    jx.write_text('<testsuites><testsuite tests="5" failures="1" errors="0" skipped="1"/></testsuites>', encoding="utf-8")
    pp = parse_pytest_results("FAILED tests/test_x.py::test_a - boom\n", "", jx, 1)
    assert pp["passed"] == 3
    assert pp["failed"] == 1
    assert pp["skipped"] == 1
    assert pp["failed_ids"] == ["tests/test_x.py::test_a"]

    trx = tmp_path / "res.trx"
    trx.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<TestRun id="1" xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">
  <ResultSummary outcome="Failed"><Counters total="2" executed="2" passed="1" failed="1" error="0" timeout="0" /></ResultSummary>
  <TestDefinitions>
    <UnitTest name="T1" id="u1"><TestMethod className="SampleApp.Tests.FooTests, SampleApp.Tests" name="T1" /></UnitTest>
  </TestDefinitions>
  <Results><UnitTestResult testId="u1" testName="T1" outcome="Failed" /></Results>
</TestRun>""",
        encoding="utf-8",
    )
    tp = parse_trx_results(trx, 1)
    assert tp["passed"] == 1
    assert tp["failed"] == 1
    assert tp["failed_ids"] == ["SampleApp.Tests.FooTests.T1"]

    log = tmp_path / "verify.log"
    t0 = time.monotonic()
    res = run_cmd([sys.executable, "-c", "import time; print('ok', flush=True); time.sleep(30)"], tmp_path, timeout=1, log_file=log)
    assert res.timed_out is True
    assert res.returncode == 124
    assert time.monotonic() - t0 < 8.0
    assert "[TIMEOUT]" in log.read_text(encoding="utf-8")


def test_apply_pr_sync_state_preserves_prev_stage_and_pr_url(tmp_path: Path) -> None:
    subprocess.run(["git", "-C", str(tmp_path), "init", "-b", "dev"], check=True, capture_output=True)
    store = RepoBoardStore(tmp_path, project_slug="demo")
    (tmp_path / "factory").mkdir()
    (tmp_path / "factory" / "board.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "001-fix",
                        "title": "Fix",
                        "stage": "needs-human",
                        "round": 1,
                        "checks": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    pr_url = "https://dev.azure.com/org/proj/_git/repo/pullrequest/1130"
    res = apply_pr_sync_state(store, store.get_job("001-fix"), "completed", "1130", dry_run=False, pr_url=pr_url)
    assert res["new_stage"] == "merged"

    job = store.get_job("001-fix")
    assert job["pr"] == pr_url
    assert job["note"] == "PR #1130 completed"
    ev = json.loads((tmp_path / "factory" / "events.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert ev["data"]["from"] == "needs-human"
    assert ev["data"]["to"] == "merged"


def test_python_ts_component_detection_and_vitest_cmd(tmp_path: Path) -> None:
    comps = _detect_py_ts_components(
        ["frontend/src/App.tsx", "backend/app/main.py", "reviews-service/app.py", "README.md"],
        configured=["backend", "frontend", "media-service", "reviews-service"],
    )
    assert comps == ["backend", "frontend", "reviews-service"]

    vcmd_default = _build_vitest_cmd(tmp_path / "vitest.json")
    assert "--maxWorkers" in vcmd_default
    assert vcmd_default[vcmd_default.index("--maxWorkers") + 1] == "50%"

    vcmd = _build_vitest_cmd(tmp_path / "vitest.json", vitest_workers="4")
    assert vcmd == [
        "npx",
        "vitest",
        "run",
        "--maxWorkers",
        "4",
        "--reporter=dot",
        "--reporter=json",
        f"--outputFile.json={tmp_path / 'vitest.json'}",
    ]

    assert _inject_vitest_workers("npx vitest run", "50%") == "npx vitest run --maxWorkers 50%"
    assert _inject_vitest_workers("npx vitest run --maxWorkers 2", "50%") == "npx vitest run --maxWorkers 2"
    assert _inject_vitest_workers("npm --prefix frontend test", "50%") == "npm --prefix frontend test"


def test_prepare_frontend_node_modules_clones_matching_lockfile_and_skips_mismatch(tmp_path: Path) -> None:
    root_fe = tmp_path / "main" / "frontend"
    wt_fe = tmp_path / "wt" / "frontend"
    (root_fe / "node_modules" / "pkg").mkdir(parents=True)
    (root_fe / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    (root_fe / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
    wt_fe.mkdir(parents=True)

    # Mismatched/missing lockfile -> does nothing
    assert _prepare_frontend_node_modules(root_fe, wt_fe) is None
    assert not (wt_fe / "node_modules").exists()

    (wt_fe / "package-lock.json").write_text('{"lockfileVersion": 2}\n', encoding="utf-8")
    assert _prepare_frontend_node_modules(root_fe, wt_fe) is None
    assert not (wt_fe / "node_modules").exists()

    # Matching lockfile -> clones (or symlinks) node_modules
    (wt_fe / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
    log_file = tmp_path / "verify.log"
    mode = _prepare_frontend_node_modules(root_fe, wt_fe, log_file=log_file)
    assert mode in ("cloned", "symlinked")
    assert (wt_fe / "node_modules" / "pkg" / "index.js").read_text(encoding="utf-8") == "module.exports = 1;\n"
    assert "prepared" in log_file.read_text(encoding="utf-8")

    # Idempotent when already present
    assert _prepare_frontend_node_modules(root_fe, wt_fe) is None


def test_terminate_stale_verify_kills_child_pgid_and_removes_pid_file(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        pid_file = job_dir / "verify.pid"
        pid_file.write_text(
            json.dumps({"pid": 99999999, "pgid": 99999999, "child_pgids": [child.pid]}),
            encoding="utf-8",
        )
        assert terminate_stale_verify(job_dir) is True
        assert child.wait(timeout=5) != 0
        assert not pid_file.exists()
        assert terminate_stale_verify(job_dir) is False
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_generic_cmd_verify_persists_board_and_skips_docs_only(tmp_path: Path, monkeypatch) -> None:
    from factory_kit import cli
    from factory_kit.workflow import workflow_init_job

    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk-home"))
    repo = tmp_path / "gen-repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "dev"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    (repo / "factory").mkdir()
    (repo / "factory" / "board.json").write_text(json.dumps({"jobs": []}), encoding="utf-8")
    (repo / "factory" / "config.json").write_text(
        json.dumps(
            {
                "project": {"slug": "gen", "name": "Gen", "stack": "generic", "forge": "github"},
                "policy": {"base_branch": "origin/dev", "e2e_enabled": False},
                "verify": {"kind": "generic", "commands": [f"{sys.executable} -c \"print('ok')\""]},
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/dev", "HEAD"], check=True, capture_output=True)

    job = workflow_init_job(repo, slug="demo", title="Demo")["id"]
    wt = repo / ".worktrees" / job
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--no-track", str(wt), "-b", f"factory/{job}", "origin/dev"], check=True, capture_output=True)
    (wt / "src.txt").write_text("code\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt), "add", "src.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-m", "feat: code"], check=True, capture_output=True)

    rc = cli.main(["--root", str(repo), "verify", job, "--worktree", str(wt)])
    assert rc == 0
    board = json.loads((repo / "factory" / "board.json").read_text(encoding="utf-8"))
    assert board["jobs"][0]["verify"]["status"] == "PASS"
    assert (repo / "factory" / "jobs" / job / "verify.md").exists()


def test_resolve_capped_workers() -> None:
    # Default when no CLI override
    assert _resolve_capped_workers(None, "3", cpu_count=8) == ("3", False)
    assert _resolve_capped_workers(None, None, default="50%", cpu_count=8) == ("50%", False)

    # Lowering workers or disabling xdist is always permitted
    assert _resolve_capped_workers("2", "4", cpu_count=8) == ("2", False)
    assert _resolve_capped_workers("0", "4", cpu_count=8) == ("0", False)
    assert _resolve_capped_workers("25%", "50%", cpu_count=8) == ("25%", False)
    assert _resolve_capped_workers("2", "50%", cpu_count=8) == ("2", False)

    # Raising workers above factory/config.json is clamped
    assert _resolve_capped_workers("6", "4", cpu_count=8) == ("4", True)
    assert _resolve_capped_workers("auto", "3", cpu_count=8) == ("3", True)
    assert _resolve_capped_workers("100%", "50%", cpu_count=8) == ("50%", True)
    assert _resolve_capped_workers("6", "50%", cpu_count=8) == ("50%", True)
    assert _resolve_capped_workers("invalid", "3", cpu_count=8) == ("3", True)

    # Without a configured cap or default, override passes through
    assert _resolve_capped_workers("4", None, default=None, cpu_count=8) == ("4", False)
