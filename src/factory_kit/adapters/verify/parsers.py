"""Deterministic test output parsers (Vitest JSON, pytest JUnit/stdout, .NET TRX)."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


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
