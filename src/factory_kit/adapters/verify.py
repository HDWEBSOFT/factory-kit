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

from factory_kit.config import load_repo_policy, utc_now_iso
from factory_kit.ingest import RepoBoardStore, atomic_write_text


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


def _render_dotnet_verify_md(
    verdict: str,
    head_sha: str,
    base: str,
    elapsed: int,
    build_res: dict[str, Any] | None,
    test_results: list[dict[str, Any]],
    frontend_results: list[dict[str, Any]] | None,
    regressions: list[str],
    pre_existing_unlisted: list[str],
    known_matched: list[str],
    errors: list[str],
    verify_log: Path,
    in_progress_note: str | None = None,
) -> str:
    lines = [
        f"VERDICT: {verdict}",
        "",
        f"Commit `{head_sha}` against `{base}` ({elapsed}s). Live log: `{verify_log}`.",
    ]
    if in_progress_note:
        lines.extend(["", in_progress_note])
    fe_results = frontend_results or []
    if build_res or test_results or fe_results:
        lines.extend(["", "## Checks"])
    if build_res:
        b_st = (
            "FAIL (TIMEOUT)"
            if build_res.get("timed_out")
            else ("PASS" if build_res["exit_code"] == 0 else f"FAIL (exit {build_res['exit_code']})")
        )
        lines.append(f"- `{build_res['command']}` → {b_st}")
        if build_res.get("output"):
            lines.append("```\n" + build_res["output"] + "\n```")
    for test_res in test_results:
        t_suf = " [TIMEOUT]" if test_res.get("timed_out") else ""
        detail = (
            f" (known: {len(known_matched)}, baseline-unlisted: {len(pre_existing_unlisted)}, regressions: {len(regressions)})"
            if test_res.get("failed_ids")
            else ""
        )
        lines.append(
            f"- `{test_res['command']}` → {test_res['passed']} passed / {test_res['failed']} failed / {test_res['skipped']} skipped{detail}{t_suf}"
        )
        if test_res.get("raw_tail"):
            lines.append("```\n" + test_res["raw_tail"] + "\n```")
    for fe_res in fe_results:
        f_st = (
            "FAIL (TIMEOUT)"
            if fe_res.get("timed_out")
            else ("PASS" if fe_res["exit_code"] == 0 else f"FAIL (exit {fe_res['exit_code']})")
        )
        lines.append(f"- `{fe_res['command']}` → {f_st}")
        if fe_res.get("output"):
            lines.append("```\n" + fe_res["output"] + "\n```")

    if errors:
        lines.extend(["", "## Build / runner errors"])
        lines.extend(f"- {e}" for e in errors)
    if regressions:
        lines.extend(["", "## Regressions (MUST FIX)"])
        lines.extend(f"- `{r}`" for r in regressions)
    if pre_existing_unlisted:
        lines.extend(["", "## Pre-existing failures (also failed on base, unlisted in known-failures.txt)"])
        lines.extend(f"- `{p}`" for p in pre_existing_unlisted)
    if known_matched:
        lines.extend(["", f"## Known failures matched ({len(known_matched)})"])
        lines.extend(f"- `{k}`" for k in known_matched)

    timed_out_any = bool(
        (build_res and build_res.get("timed_out"))
        or any(tr.get("timed_out") for tr in test_results)
        or any(fr.get("timed_out") for fr in fe_results)
    )
    if timed_out_any and verify_log.exists():
        tail = verify_log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
        lines.extend(["", "## Last 40 lines of verify.log", "```", *tail, "```"])

    return "\n".join(lines) + "\n"


def run_dotnet_verify(
    root: Path,
    job_id: str,
    worktree: Path,
    base_override: str | None = None,
    no_baseline: bool = False,
    timeout: int = 900,
    project_slug: str | None = None,
) -> dict[str, Any]:
    from factory_kit.workflow import git_diff_files, git_output, load_known_entries, sync_repo_to_db

    store = RepoBoardStore(root, project_slug=project_slug or root.name)
    store.get_job(job_id)
    policy = load_repo_policy(store.root, stack_hint="dotnet")
    verify_cfg = policy.get("verify") or {}
    base = base_override or policy["base_branch"]
    solution = str(verify_cfg.get("solution") or f"{root.name}.sln")

    test_projects_cfg = verify_cfg.get("test_projects")
    if isinstance(test_projects_cfg, list) and [str(p).strip() for p in test_projects_cfg if str(p).strip()]:
        test_projects = [str(p).strip() for p in test_projects_cfg if str(p).strip()]
    else:
        test_projects = [str(verify_cfg.get("test_project") or "tests/")]

    frontend_dir = str(verify_cfg.get("frontend_dir") or "").strip("/")
    frontend_commands = [str(c).strip() for c in (verify_cfg.get("frontend_commands") or []) if str(c).strip()]

    wt = worktree.expanduser().resolve()
    kf_path = store.factory_dir / "known-failures.txt"

    started = time.monotonic()
    head_sha = git_output(wt, ["rev-parse", "HEAD"])
    changed = git_diff_files(wt, f"{base}...HEAD")
    docs_only = len(changed) > 0 and all(f.endswith(".md") or f.startswith("docs/") for f in changed)

    job_dir = store.factory_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    verify_path = job_dir / "verify.md"
    verify_log = job_dir / "verify.log"

    if docs_only:
        elapsed = int(time.monotonic() - started)
        atomic_write_text(
            verify_path,
            f"VERDICT: PASS\n\nVerified commit `{head_sha}` in {elapsed}s (docs-only change; dotnet suite skipped).\n",
        )
        summary = {
            "status": "PASS",
            "head_sha": head_sha,
            "regressions": [],
            "known_failures": 0,
            "pre_existing_unlisted": [],
            "errors": [],
            "duration_seconds": elapsed,
        }
        store.update_job(job_id, lambda j: {**j, "verify": summary, "updated": utc_now_iso()})
        store.emit_event(job_id, "verify.completed", summary)
        sync_repo_to_db(store.root)
        return {"job_id": job_id, **summary, "verify_file": str(verify_path)}

    fe_prefix = f"{frontend_dir}/" if frontend_dir else ""
    non_doc_changed = [f for f in changed if not (f.endswith(".md") or f.startswith("docs/"))]
    run_frontend = bool(frontend_commands) and (
        not non_doc_changed or (bool(fe_prefix) and any(f.startswith(fe_prefix) for f in non_doc_changed))
    )
    run_dotnet = (
        (not frontend_commands)
        or (not non_doc_changed)
        or (not fe_prefix)
        or any(not f.startswith(fe_prefix) for f in non_doc_changed)
    )

    components: list[str] = []
    if run_dotnet:
        components.append("`dotnet build` and `dotnet test`")
    if run_frontend:
        components.append("frontend verify commands")

    atomic_write_text(verify_log, f"verify started at {utc_now_iso()} (pid={os.getpid()}) commit={head_sha}\n")
    atomic_write_text(
        verify_path,
        _render_dotnet_verify_md(
            "RUNNING",
            head_sha,
            base,
            0,
            None,
            [],
            [],
            [],
            [],
            [],
            [],
            verify_log,
            in_progress_note=f"Started at {utc_now_iso()} (pid {os.getpid()}). Running {' + '.join(components) or 'verify'}.",
        ),
    )

    errors: list[str] = []
    known_matched: list[str] = []
    pre_existing_unlisted: list[str] = []
    regressions: list[str] = []
    build_res: dict[str, Any] | None = None
    test_results: list[dict[str, Any]] = []
    frontend_results: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix=f"verify-{job_id}-") as tmp_str:
        tmp_dir = Path(tmp_str)
        if run_dotnet:
            build_cmd = ["dotnet", "build", solution, "--no-restore"]
            b_proc = run_cmd(build_cmd, wt, timeout=min(300, timeout), log_file=verify_log)
            build_res = {
                "command": " ".join(build_cmd),
                "exit_code": b_proc.returncode,
                "timed_out": b_proc.timed_out,
                "output": b_proc.stdout.strip()[-2000:] if b_proc.returncode != 0 else "",
            }
            if b_proc.timed_out:
                errors.append(f"dotnet build timed out after {min(300, timeout)}s")
            elif b_proc.returncode != 0:
                errors.append(f"dotnet build failed (exit {b_proc.returncode})")
            else:
                atomic_write_text(
                    verify_path,
                    _render_dotnet_verify_md(
                        "RUNNING",
                        head_sha,
                        base,
                        int(time.monotonic() - started),
                        build_res,
                        [],
                        [],
                        [],
                        [],
                        [],
                        errors,
                        verify_log,
                        in_progress_note=f"Build succeeded. Running {len(test_projects)} test project(s)...",
                    ),
                )

                known_entries = load_known_entries(kf_path)
                unlisted_by_project: dict[str, list[str]] = {}
                seen_known: set[str] = set()

                for idx, test_proj in enumerate(test_projects):
                    trx_path = tmp_dir / f"results-{idx}.trx"
                    test_cmd = [
                        "dotnet",
                        "test",
                        test_proj,
                        "--no-build",
                        "--logger",
                        f"trx;LogFileName={trx_path}",
                    ]
                    t_proc = run_cmd(test_cmd, wt, timeout=timeout, log_file=verify_log)
                    parsed = parse_trx_results(trx_path, t_proc.returncode)
                    if t_proc.timed_out:
                        parsed["collection_or_runtime_error"] = True
                        errors.append(f"dotnet test ({test_proj}) timed out after {timeout}s")
                    elif parsed["collection_or_runtime_error"]:
                        errors.append(f"dotnet test ({test_proj}) exited {t_proc.returncode} with no parsed failed tests")

                    test_results.append(
                        {
                            "command": f"dotnet test {test_proj} --no-build",
                            "exit_code": t_proc.returncode,
                            "timed_out": t_proc.timed_out,
                            "raw_tail": t_proc.stdout.strip()[-2000:]
                            if (parsed["collection_or_runtime_error"] or t_proc.timed_out)
                            else "",
                            **parsed,
                        }
                    )

                    for fid in parsed["failed_ids"]:
                        if fid in known_entries:
                            if fid not in seen_known:
                                seen_known.add(fid)
                                known_matched.append(fid)
                        else:
                            unlisted_by_project.setdefault(test_proj, []).append(fid)

                if unlisted_by_project:
                    if no_baseline:
                        for fids in unlisted_by_project.values():
                            regressions.extend(fids)
                    else:
                        baseline_wt = store.root / ".worktrees" / f".verify-baseline-{job_id}"
                        try:
                            if baseline_wt.exists():
                                subprocess.run(
                                    ["git", "-C", str(store.root), "worktree", "remove", "--force", str(baseline_wt)],
                                    capture_output=True,
                                    text=True,
                                )
                            subprocess.run(
                                ["git", "-C", str(store.root), "worktree", "add", "--detach", str(baseline_wt), base],
                                capture_output=True,
                                text=True,
                                check=True,
                            )
                            run_cmd(["dotnet", "restore", solution], baseline_wt, timeout=min(300, timeout), log_file=verify_log)
                            run_cmd(
                                ["dotnet", "build", solution, "--no-restore"],
                                baseline_wt,
                                timeout=min(300, timeout),
                                log_file=verify_log,
                            )
                            for b_idx, (test_proj, proj_unlisted) in enumerate(unlisted_by_project.items()):
                                filter_terms = "|".join(f"FullyQualifiedName~{u.split('(', 1)[0]}" for u in proj_unlisted)
                                base_trx = tmp_dir / f"baseline-{b_idx}.trx"
                                run_cmd(
                                    [
                                        "dotnet",
                                        "test",
                                        test_proj,
                                        "--no-build",
                                        "--filter",
                                        filter_terms,
                                        "--logger",
                                        f"trx;LogFileName={base_trx}",
                                    ],
                                    baseline_wt,
                                    timeout=timeout,
                                    log_file=verify_log,
                                )
                                base_failed = set(parse_trx_results(base_trx)["failed_ids"])
                                for u in proj_unlisted:
                                    if u in base_failed:
                                        pre_existing_unlisted.append(u)
                                    else:
                                        regressions.append(u)
                        finally:
                            if baseline_wt.exists():
                                subprocess.run(
                                    ["git", "-C", str(store.root), "worktree", "remove", "--force", str(baseline_wt)],
                                    capture_output=True,
                                    text=True,
                                )

        if run_frontend:
            atomic_write_text(
                verify_path,
                _render_dotnet_verify_md(
                    "RUNNING",
                    head_sha,
                    base,
                    int(time.monotonic() - started),
                    build_res,
                    test_results,
                    frontend_results,
                    regressions,
                    pre_existing_unlisted,
                    known_matched,
                    errors,
                    verify_log,
                    in_progress_note="Running frontend verify commands...",
                ),
            )
            for cmd in frontend_commands:
                f_proc = run_cmd(cmd, wt, timeout=timeout, log_file=verify_log, shell=True)
                frontend_results.append(
                    {
                        "command": cmd,
                        "exit_code": f_proc.returncode,
                        "timed_out": f_proc.timed_out,
                        "output": f_proc.stdout.strip()[-2000:] if (f_proc.returncode != 0 or f_proc.timed_out) else "",
                    }
                )
                if f_proc.timed_out:
                    errors.append(f"`{cmd}` timed out after {timeout}s")
                elif f_proc.returncode != 0:
                    errors.append(f"`{cmd}` exited {f_proc.returncode}")

    elapsed = int(time.monotonic() - started)
    status = "PASS" if (not errors and not regressions) else "FAIL"

    atomic_write_text(
        verify_path,
        _render_dotnet_verify_md(
            status,
            head_sha,
            base,
            elapsed,
            build_res,
            test_results,
            frontend_results,
            regressions,
            pre_existing_unlisted,
            known_matched,
            errors,
            verify_log,
        ),
    )

    summary = {
        "status": status,
        "head_sha": head_sha,
        "regressions": regressions,
        "known_failures": len(known_matched),
        "pre_existing_unlisted": pre_existing_unlisted,
        "errors": errors,
        "duration_seconds": elapsed,
    }
    store.update_job(job_id, lambda j: {**j, "verify": summary, "updated": utc_now_iso()})
    store.emit_event(job_id, "verify.completed", summary)
    sync_repo_to_db(store.root)
    return {"job_id": job_id, **summary, "verify_file": str(verify_path), "verify_log": str(verify_log)}
