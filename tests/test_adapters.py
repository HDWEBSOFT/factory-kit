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
    parse_pytest_results,
    parse_trx_results,
    parse_vitest_json,
    run_cmd,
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
