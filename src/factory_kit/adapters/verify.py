"""Stack-agnostic deterministic verification adapters with process-group timeouts and live logging."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from factory_kit.config import utc_now_iso
from factory_kit.ingest import atomic_write_text


@dataclass
class CmdResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


def run_cmd(
    cmd: list[str] | str,
    cwd: Path,
    timeout: int = 900,
    log_file: Path | None = None,
    shell: bool = False,
) -> CmdResult:
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh_ctx = log_file.open("a+", encoding="utf-8", errors="replace")
    else:
        fh_ctx = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")

    cmd_label = cmd if isinstance(cmd, str) else " ".join(cmd)
    with fh_ctx as fh:
        fh.seek(0, os.SEEK_END)
        if log_file is not None:
            fh.write(f"\n=== [{utc_now_iso()}] {cmd_label} (cwd={cwd}) ===\n")
            fh.flush()
        start_offset = fh.tell()

        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=fh,
            stderr=subprocess.STDOUT,
            text=True,
            shell=shell,
            start_new_session=True,
        )
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait()
            fh.seek(0, os.SEEK_END)
            fh.write(f"\n[TIMEOUT] Command exceeded {timeout}s and was terminated (pgid={proc.pid}).\n")
            fh.flush()

        fh.seek(start_offset)
        captured = fh.read()
        rc = 124 if timed_out else int(proc.returncode or 0)
        return CmdResult(returncode=rc, stdout=captured, stderr="", timed_out=timed_out)


def parse_vitest_json(json_path: Path, frontend_dir: Path) -> dict[str, Any]:
    data = json.loads(json_path.read_text(encoding="utf-8"))
    try:
        fe_resolved = frontend_dir.resolve()
    except OSError:
        fe_resolved = frontend_dir
    fe_prefix = str(fe_resolved).replace("\\", "/").rstrip("/") + "/"
    fe_raw_prefix = str(frontend_dir).replace("\\", "/").rstrip("/") + "/"

    failed_ids: list[str] = []
    passed = 0
    failed = 0
    skipped = 0
    has_summary = "numPassedTests" in data or "numFailedTests" in data

    for tr in data.get("testResults", []):
        raw_name = str(tr.get("name", ""))
        norm_name = raw_name.replace("\\", "/")
        rel_path = norm_name
        try:
            rel_path = str(Path(raw_name).resolve().relative_to(fe_resolved)).replace("\\", "/")
        except Exception:
            if norm_name.startswith(fe_prefix):
                rel_path = norm_name[len(fe_prefix) :]
            elif norm_name.startswith(fe_raw_prefix):
                rel_path = norm_name[len(fe_raw_prefix) :]

        assertions = tr.get("assertionResults") or []
        if not assertions and tr.get("status") == "failed":
            failed_ids.append(rel_path)
            if not has_summary:
                failed += 1
            continue

        for ar in assertions:
            status = ar.get("status")
            if status == "passed":
                if not has_summary:
                    passed += 1
            elif status == "failed":
                if not has_summary:
                    failed += 1
                ancestors = [str(a) for a in (ar.get("ancestorTitles") or []) if a]
                title = str(ar.get("title") or "")
                parts = [rel_path, *ancestors, title]
                failed_ids.append(" > ".join(p for p in parts if p))
            else:
                if not has_summary:
                    skipped += 1

    if has_summary:
        passed = int(data.get("numPassedTests", 0))
        failed = int(data.get("numFailedTests", 0))
        skipped = int(data.get("numPendingTests", 0)) + int(data.get("numTodoTests", 0))

    collection_error = (not bool(data.get("success", True))) and len(failed_ids) == 0 and failed == 0
    return {
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "failed_ids": failed_ids,
        "collection_or_runtime_error": collection_error,
    }


def parse_pytest_results(
    stdout: str,
    stderr: str,
    junit_path: Path | None,
    returncode: int,
) -> dict[str, Any]:
    passed = 0
    failed = 0
    skipped = 0
    failed_ids: list[str] = []
    seen: set[str] = set()

    for line in (stdout or "").splitlines():
        m = re.match(r"^(?:FAILED|ERROR)\s+(.+?)(?:\s+-\s+.*)?$", line.strip())
        if m:
            nodeid = m.group(1).strip()
            if nodeid and nodeid not in seen:
                seen.add(nodeid)
                failed_ids.append(nodeid)

    if junit_path and junit_path.exists():
        try:
            tree = ET.parse(junit_path)
            root_el = tree.getroot()
            suites = [root_el] if root_el.tag == "testsuite" else list(root_el.findall(".//testsuite"))
            total_tests = sum(int(s.attrib.get("tests", 0)) for s in suites)
            total_failures = sum(int(s.attrib.get("failures", 0)) for s in suites)
            total_errors = sum(int(s.attrib.get("errors", 0)) for s in suites)
            total_skipped = sum(int(s.attrib.get("skipped", 0)) for s in suites)
            failed = total_failures + total_errors
            skipped = total_skipped
            passed = max(0, total_tests - failed - skipped)

            if not failed_ids and failed > 0:
                for tc in root_el.findall(".//testcase"):
                    if tc.find("failure") is not None or tc.find("error") is not None:
                        cls = tc.attrib.get("classname", "")
                        name = tc.attrib.get("name", "")
                        fallback_id = f"{cls}::{name}" if cls else name
                        if fallback_id and fallback_id not in seen:
                            seen.add(fallback_id)
                            failed_ids.append(fallback_id)
        except ET.ParseError:
            pass

    if returncode != 0 and not failed_ids and failed == 0:
        m_pass = re.search(r"(\d+)\s+passed", stdout or "")
        m_fail = re.search(r"(\d+)\s+(?:failed|error)", stdout or "")
        m_skip = re.search(r"(\d+)\s+skipped", stdout or "")
        if m_pass:
            passed = int(m_pass.group(1))
        if m_fail:
            failed = int(m_fail.group(1))
        if m_skip:
            skipped = int(m_skip.group(1))

    collection_error = returncode != 0 and len(failed_ids) == 0
    return {
        "passed": passed,
        "failed": max(failed, len(failed_ids)),
        "skipped": skipped,
        "failed_ids": failed_ids,
        "collection_or_runtime_error": collection_error,
    }


def parse_trx_results(trx_path: Path, returncode: int = 0) -> dict[str, Any]:
    if not trx_path.exists():
        return {
            "passed": 0,
            "failed": 0,
            "skipped": 0,
            "failed_ids": [],
            "collection_or_runtime_error": returncode != 0,
        }

    tree = ET.parse(trx_path)
    root = tree.getroot()

    id_to_fqn: dict[str, str] = {}
    for ut in root.findall(".//{*}UnitTest"):
        ut_id = ut.attrib.get("id", "")
        tm = ut.find(".//{*}TestMethod")
        if not ut_id or tm is None:
            continue
        cls_raw = tm.attrib.get("className", "")
        cls_name = cls_raw.split(",", 1)[0].strip()
        method_name = tm.attrib.get("name", "").strip()
        if cls_name and method_name:
            id_to_fqn[ut_id] = method_name if method_name.startswith(f"{cls_name}.") else f"{cls_name}.{method_name}"

    passed = 0
    failed = 0
    skipped = 0
    failed_ids: list[str] = []
    seen: set[str] = set()

    for res in root.findall(".//{*}UnitTestResult"):
        outcome = str(res.attrib.get("outcome", "")).strip().lower()
        if outcome == "passed":
            passed += 1
        elif outcome in ("failed", "error", "timeout", "aborted"):
            failed += 1
            test_id = res.attrib.get("testId", "")
            test_name = res.attrib.get("testName", "").strip()
            fqn = id_to_fqn.get(test_id)
            if fqn and test_name.startswith(fqn):
                label = test_name
            elif fqn and "(" in test_name and "(" not in fqn:
                label = f"{fqn}{test_name[test_name.index('(') :]}"
            else:
                label = fqn or test_name
            if label and label not in seen:
                seen.add(label)
                failed_ids.append(label)
        elif outcome in ("notexecuted", "inconclusive", "pending"):
            skipped += 1

    counters = root.find(".//{*}ResultSummary/{*}Counters")
    if counters is not None:
        c_passed = int(counters.attrib.get("passed", passed))
        c_failed = (
            int(counters.attrib.get("failed", 0))
            + int(counters.attrib.get("error", 0))
            + int(counters.attrib.get("timeout", 0))
        )
        c_total = int(counters.attrib.get("total", c_passed + c_failed + skipped))
        c_exec = int(counters.attrib.get("executed", c_passed + c_failed))
        passed = c_passed
        failed = max(c_failed, len(failed_ids))
        skipped = max(skipped, max(0, c_total - c_exec))

    collection_error = returncode != 0 and len(failed_ids) == 0
    return {
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "failed_ids": failed_ids,
        "collection_or_runtime_error": collection_error,
    }


def run_generic_verify(
    worktree: Path,
    commands: list[str],
    verify_md: Path,
    verify_log: Path,
    head_sha: str,
    base: str,
    timeout: int = 600,
) -> dict[str, Any]:
    started = time.monotonic()
    atomic_write_text(verify_log, f"verify started at {utc_now_iso()} commit={head_sha}\n")
    errors: list[str] = []
    lines = ["VERDICT: RUNNING", "", f"Commit `{head_sha}` against `{base}`. Live log: `{verify_log}`."]
    atomic_write_text(verify_md, "\n".join(lines) + "\n")

    results: list[str] = []
    for cmd in commands:
        proc = run_cmd(cmd, worktree, timeout=timeout, log_file=verify_log, shell=True)
        if proc.timed_out:
            errors.append(f"`{cmd}` timed out after {timeout}s")
            results.append(f"- `{cmd}` → FAIL (TIMEOUT)")
        elif proc.returncode != 0:
            errors.append(f"`{cmd}` exited {proc.returncode}")
            results.append(f"- `{cmd}` → FAIL (exit {proc.returncode})")
        else:
            results.append(f"- `{cmd}` → PASS")

    elapsed = int(time.monotonic() - started)
    status = "PASS" if not errors else "FAIL"
    out_lines = [
        f"VERDICT: {status}",
        "",
        f"Commit `{head_sha}` against `{base}` ({elapsed}s). Live log: `{verify_log}`.",
        "",
        "## Checks",
        *(results or ["- No verify commands configured in `factory/config.json`."]),
    ]
    if errors:
        out_lines.extend(["", "## Errors", *(f"- {e}" for e in errors)])
    atomic_write_text(verify_md, "\n".join(out_lines) + "\n")
    return {"status": status, "head_sha": head_sha, "errors": errors, "duration_seconds": elapsed}
