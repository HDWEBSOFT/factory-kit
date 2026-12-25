"""Stack-agnostic deterministic verification adapters with process-group timeouts and live logging."""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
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


_PROC_LOCK = threading.Lock()
_ACTIVE_CHILD_PGIDS: set[int] = set()
_ACTIVE_PID_FILES: set[Path] = set()


def _write_verify_pid_file(pid_path: Path) -> None:
    payload = {
        "pid": os.getpid(),
        "pgid": os.getpgrp(),
        "child_pgids": sorted(_ACTIVE_CHILD_PGIDS),
        "updated": utc_now_iso(),
    }
    try:
        atomic_write_text(pid_path, json.dumps(payload) + "\n")
    except OSError:
        pass


def _sync_active_pid_files() -> None:
    for pid_path in list(_ACTIVE_PID_FILES):
        _write_verify_pid_file(pid_path)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _pid_looks_like_factory_verify(pid: int) -> bool:
    try:
        proc = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return False
    cmd = (proc.stdout or "").lower()
    return "factory-kit" in cmd or "factory_kit" in cmd or "verify" in cmd


def terminate_stale_verify(job_dir: Path) -> bool:
    """Stop any lingering verify process and its child process groups recorded in `verify.pid`."""
    pid_path = job_dir / "verify.pid"
    if not pid_path.exists():
        return False
    try:
        raw = pid_path.read_text(encoding="utf-8").strip()
        data = json.loads(raw) if raw.startswith("{") else {"pid": int(raw)}
    except (OSError, ValueError, json.JSONDecodeError):
        pid_path.unlink(missing_ok=True)
        return False

    my_pid = os.getpid()
    my_pgid = os.getpgrp()
    killed = False

    child_pgids = [int(p) for p in (data.get("child_pgids") or []) if isinstance(p, int) and p > 0 and p != my_pgid]
    for pgid in child_pgids:
        try:
            os.killpg(pgid, signal.SIGTERM)
            killed = True
        except OSError:
            pass

    stale_pid = data.get("pid")
    if isinstance(stale_pid, int) and stale_pid > 0 and stale_pid != my_pid and _pid_is_alive(stale_pid):
        if _pid_looks_like_factory_verify(stale_pid):
            try:
                os.kill(stale_pid, signal.SIGTERM)
                killed = True
            except OSError:
                pass

    if killed:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            still_up = (
                isinstance(stale_pid, int)
                and stale_pid > 0
                and stale_pid != my_pid
                and _pid_is_alive(stale_pid)
            )
            if not still_up:
                break
            time.sleep(0.1)
        for pgid in child_pgids:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        if isinstance(stale_pid, int) and stale_pid > 0 and stale_pid != my_pid and _pid_is_alive(stale_pid):
            if _pid_looks_like_factory_verify(stale_pid):
                try:
                    os.kill(stale_pid, signal.SIGKILL)
                except OSError:
                    pass

    pid_path.unlink(missing_ok=True)
    return killed


@contextlib.contextmanager
def _verify_pid_guard(job_dir: Path) -> Iterator[None]:
    job_dir.mkdir(parents=True, exist_ok=True)
    terminate_stale_verify(job_dir)
    pid_path = job_dir / "verify.pid"
    with _PROC_LOCK:
        _ACTIVE_PID_FILES.add(pid_path)
        _write_verify_pid_file(pid_path)
    try:
        yield
    finally:
        with _PROC_LOCK:
            _ACTIVE_PID_FILES.discard(pid_path)
        try:
            if pid_path.exists():
                cur = json.loads(pid_path.read_text(encoding="utf-8"))
                if cur.get("pid") == os.getpid():
                    pid_path.unlink(missing_ok=True)
        except (OSError, ValueError, json.JSONDecodeError):
            pid_path.unlink(missing_ok=True)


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
        with _PROC_LOCK:
            _ACTIVE_CHILD_PGIDS.add(proc.pid)
            _sync_active_pid_files()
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
        finally:
            with _PROC_LOCK:
                _ACTIVE_CHILD_PGIDS.discard(proc.pid)
                _sync_active_pid_files()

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
    vitest_workers: str | None = None,
    timeout: int = 900,
    project_slug: str | None = None,
    standalone_out: Path | None = None,
    allow_uncapped_workers: bool = False,
) -> dict[str, Any]:
    from factory_kit.workflow import git_diff_files, git_output, load_known_entries, sync_repo_to_db

    store = RepoBoardStore(root, project_slug=project_slug or root.name)
    if standalone_out is None:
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
    if allow_uncapped_workers and vitest_workers is not None:
        eff_vitest_workers, _vitest_clamped = str(vitest_workers).strip() or "50%", False
    else:
        eff_vitest_workers, _vitest_clamped = _resolve_capped_workers(
            vitest_workers,
            verify_cfg.get("vitest_workers"),
            default="50%",
        )

    wt = worktree.expanduser().resolve()
    kf_path = store.factory_dir / "known-failures.txt"

    started = time.monotonic()
    head_sha = git_output(wt, ["rev-parse", "HEAD"])
    changed = git_diff_files(wt, f"{base}...HEAD")
    docs_only = len(changed) > 0 and all(f.endswith(".md") or f.startswith("docs/") for f in changed)

    job_dir = standalone_out.expanduser().resolve() if standalone_out is not None else (store.factory_dir / "jobs" / job_id)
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
        if standalone_out is not None:
            atomic_write_text(job_dir / "verify-summary.json", json.dumps(summary, indent=2) + "\n")
        else:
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

    with _verify_pid_guard(job_dir), tempfile.TemporaryDirectory(prefix=f"verify-{job_id}-") as tmp_str:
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
            if frontend_dir:
                _prepare_frontend_node_modules(store.root / frontend_dir, wt / frontend_dir, log_file=verify_log)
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
                run_cmd_str = _inject_vitest_workers(cmd, eff_vitest_workers)
                f_proc = run_cmd(run_cmd_str, wt, timeout=timeout, log_file=verify_log, shell=True)
                frontend_results.append(
                    {
                        "command": run_cmd_str,
                        "exit_code": f_proc.returncode,
                        "timed_out": f_proc.timed_out,
                        "output": f_proc.stdout.strip()[-2000:] if (f_proc.returncode != 0 or f_proc.timed_out) else "",
                    }
                )
                if f_proc.timed_out:
                    errors.append(f"`{run_cmd_str}` timed out after {timeout}s")
                elif f_proc.returncode != 0:
                    errors.append(f"`{run_cmd_str}` exited {f_proc.returncode}")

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
    if standalone_out is not None:
        atomic_write_text(job_dir / "verify-summary.json", json.dumps(summary, indent=2) + "\n")
    else:
        store.update_job(job_id, lambda j: {**j, "verify": summary, "updated": utc_now_iso()})
        store.emit_event(job_id, "verify.completed", summary)
        sync_repo_to_db(store.root)
    return {"job_id": job_id, **summary, "verify_file": str(verify_path), "verify_log": str(verify_log)}


FRONTEND_LOCKFILES = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
)


def _files_identical(p1: Path, p2: Path) -> bool:
    if not p1.exists() or not p2.exists():
        return False
    return p1.read_bytes() == p2.read_bytes()


def _lockfiles_match(root_fe: Path, wt_fe: Path) -> bool:
    matched = False
    for name in FRONTEND_LOCKFILES:
        r_lock = root_fe / name
        w_lock = wt_fe / name
        if r_lock.exists() or w_lock.exists():
            if not _files_identical(r_lock, w_lock):
                return False
            matched = True
    return matched


def _prepare_frontend_node_modules(
    root_fe: Path,
    wt_fe: Path,
    log_file: Path | None = None,
) -> str | None:
    """Populate a worktree's frontend/node_modules from the main checkout when lockfiles match.

    Prefers copy-on-write directory clones (`cp -cR` on macOS APFS, `cp --reflink=always -a` on
    Linux) so tools that check `isDirectory()` (such as Docker allowlist checks) see a real
    directory rather than a symlink, falling back to a symlink when cloning is unavailable.
    Never installs or downloads packages.
    """
    root_nm = root_fe / "node_modules"
    wt_nm = wt_fe / "node_modules"
    if not wt_fe.exists() or wt_nm.exists() or wt_nm.is_symlink() or not root_nm.exists():
        return None
    if not _lockfiles_match(root_fe, wt_fe):
        return None

    mode: str | None = None
    if sys.platform == "darwin":
        proc = subprocess.run(["cp", "-cR", str(root_nm), str(wt_nm)], capture_output=True, text=True)
        if proc.returncode == 0:
            mode = "cloned"
        elif wt_nm.exists() and not wt_nm.is_symlink():
            shutil.rmtree(wt_nm, ignore_errors=True)
    elif sys.platform.startswith("linux"):
        proc = subprocess.run(["cp", "--reflink=always", "-a", str(root_nm), str(wt_nm)], capture_output=True, text=True)
        if proc.returncode == 0:
            mode = "cloned"
        elif wt_nm.exists() and not wt_nm.is_symlink():
            shutil.rmtree(wt_nm, ignore_errors=True)

    if mode is None:
        try:
            os.symlink(root_nm, wt_nm)
            mode = "symlinked"
        except OSError:
            return None

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"\n=== [{utc_now_iso()}] prepared {wt_nm} ({mode} from {root_nm}) ===\n")
    return mode


def _worker_budget(value: str, cpu_count: int) -> float | None:
    raw = value.strip().lower()
    if not raw:
        return None
    if raw in ("auto", "logical"):
        return float(max(1, cpu_count))
    if raw.endswith("%"):
        try:
            pct = float(raw[:-1].strip())
        except ValueError:
            return None
        if pct <= 0:
            return 0.0
        return max(1.0, (max(1, cpu_count) * pct) / 100.0)
    try:
        num = float(raw)
    except ValueError:
        return None
    return max(0.0, num)


def _resolve_capped_workers(
    override: str | None,
    configured: Any,
    *,
    default: str | None = None,
    cpu_count: int | None = None,
) -> tuple[str | None, bool]:
    """Resolve worker count, capping any CLI override at the repo's configured ceiling.

    Returns ``(effective_value, was_clamped)``. Lowering workers (including ``0``)
    is always permitted; raising workers above ``factory/config.json`` is clamped.
    """
    cap = str(configured).strip() if configured is not None and str(configured).strip() else default
    if override is None or not str(override).strip():
        return cap, False
    req = str(override).strip()
    if cap is None:
        return req, False
    if req == "0":
        return "0", False
    cpus = max(1, int(cpu_count if cpu_count is not None else (os.cpu_count() or 4)))
    req_budget = _worker_budget(req, cpus)
    cap_budget = _worker_budget(cap, cpus)
    if req_budget is None:
        return cap, True
    if cap_budget is not None and req_budget > cap_budget:
        return cap, True
    return req, False


def _inject_vitest_workers(cmd: str, vitest_workers: str | None) -> str:
    if not vitest_workers or not str(vitest_workers).strip():
        return cmd
    if re.search(r"\bvitest\b", cmd) and "--maxWorkers" not in cmd:
        return f"{cmd} --maxWorkers {str(vitest_workers).strip()}"
    return cmd


def _detect_py_ts_components(changed_files: list[str], configured: list[str] | None = None) -> list[str]:
    order = tuple(configured) if configured else ("backend", "frontend")
    touched = {f.split("/", 1)[0] for f in changed_files if "/" in f}
    return [c for c in order if c in touched]


def _build_pytest_cmd(junit_out: Path, pytest_workers: str | None = None) -> list[str]:
    cmd = ["uv", "run", "pytest"]
    if pytest_workers is not None:
        cmd.extend(["-n", str(pytest_workers)])
    cmd.extend(["--tb=no", "-q", "-r", "fE", f"--junitxml={junit_out}"])
    return cmd


def _build_vitest_cmd(
    json_out: Path,
    vitest_workers: str | None = "50%",
    targets: list[str] | None = None,
) -> list[str]:
    cmd = ["npx", "vitest", "run"]
    if targets:
        cmd.extend(targets)
    if vitest_workers is not None and str(vitest_workers).strip():
        cmd.extend(["--maxWorkers", str(vitest_workers).strip()])
    cmd.extend(["--reporter=dot", "--reporter=json", f"--outputFile.json={json_out}"])
    return cmd


def _run_py_ts_component_suite(
    component: str,
    comp_dir: Path,
    tmp_dir: Path,
    pytest_workers: str | None = None,
    vitest_workers: str | None = "50%",
    timeout: int = 900,
    pre_check_timeout: int | None = None,
    log_file: Path | None = None,
) -> dict[str, Any]:
    pre_checks: list[dict[str, Any]] = []
    pre_timeout = min(int(pre_check_timeout or 360), timeout)

    if component == "frontend":
        for label, cmd in (
            ("lint", ["npm", "run", "lint"]),
            ("type-check", ["npm", "run", "type-check"]),
        ):
            proc = run_cmd(cmd, comp_dir, timeout=pre_timeout, log_file=log_file)
            pre_checks.append(
                {
                    "name": label,
                    "command": " ".join(cmd),
                    "exit_code": proc.returncode,
                    "timed_out": proc.timed_out,
                    "output": proc.stdout.strip()[-2000:] if proc.returncode != 0 else "",
                }
            )
        json_out = tmp_dir / "frontend-vitest.json"
        test_cmd = _build_vitest_cmd(json_out, vitest_workers=vitest_workers)
        proc = run_cmd(test_cmd, comp_dir, timeout=timeout, log_file=log_file)
        if json_out.exists() and not proc.timed_out:
            parsed = parse_vitest_json(json_out, comp_dir)
        else:
            parsed = {
                "passed": 0,
                "failed": 0,
                "skipped": 0,
                "failed_ids": [],
                "collection_or_runtime_error": proc.returncode != 0 or proc.timed_out,
            }
        return {
            "component": component,
            "pre_checks": pre_checks,
            "test_command": " ".join(a for a in test_cmd if not a.startswith("--outputFile")),
            "test_exit_code": proc.returncode,
            "timed_out": proc.timed_out,
            **parsed,
            "raw_tail": proc.stdout.strip()[-2000:] if (parsed["collection_or_runtime_error"] or proc.timed_out) else "",
        }

    for label, cmd in (
        ("ruff-check", ["uv", "run", "ruff", "check", "."]),
        ("ruff-format", ["uv", "run", "ruff", "format", "--check", "."]),
    ):
        proc = run_cmd(cmd, comp_dir, timeout=pre_timeout, log_file=log_file)
        pre_checks.append(
            {
                "name": label,
                "command": " ".join(cmd),
                "exit_code": proc.returncode,
                "timed_out": proc.timed_out,
                "output": proc.stdout.strip()[-2000:] if proc.returncode != 0 else "",
            }
        )

    junit_out = tmp_dir / f"{component}-junit.xml"
    pytest_cmd = _build_pytest_cmd(junit_out, pytest_workers=pytest_workers)
    proc = run_cmd(pytest_cmd, comp_dir, timeout=timeout, log_file=log_file)
    parsed = parse_pytest_results(proc.stdout, proc.stderr, junit_out, proc.returncode)
    if proc.timed_out:
        parsed["collection_or_runtime_error"] = True
    return {
        "component": component,
        "pre_checks": pre_checks,
        "test_command": " ".join(pytest_cmd[:-1]),
        "test_exit_code": proc.returncode,
        "timed_out": proc.timed_out,
        **parsed,
        "raw_tail": proc.stdout.strip()[-2000:] if (parsed["collection_or_runtime_error"] or proc.timed_out) else "",
    }


def _baseline_recheck_py_ts(
    component: str,
    baseline_root: Path,
    worktree_root: Path,
    new_ids: list[str],
    tmp_dir: Path,
    vitest_workers: str | None = "50%",
    timeout: int = 900,
    log_file: Path | None = None,
) -> tuple[list[str], list[str]]:
    base_comp = baseline_root / component
    wt_comp = worktree_root / component
    if not base_comp.exists():
        return [], list(new_ids)

    if component == "frontend":
        wt_nm = wt_comp / "node_modules"
        base_nm = base_comp / "node_modules"
        if wt_nm.exists() and not base_nm.exists() and _files_identical(wt_comp / "package-lock.json", base_comp / "package-lock.json"):
            os.symlink(wt_nm, base_nm)
        elif not base_nm.exists():
            run_cmd(["npm", "ci"], base_comp, timeout=timeout, log_file=log_file)

        target_files = sorted({tid.split(" > ", 1)[0] for tid in new_ids})
        existing_targets = [f for f in target_files if (base_comp / f).exists()]
        if not existing_targets:
            return [], list(new_ids)
        json_out = tmp_dir / "baseline-vitest.json"
        run_cmd(
            _build_vitest_cmd(json_out, vitest_workers=vitest_workers, targets=existing_targets),
            base_comp,
            timeout=timeout,
            log_file=log_file,
        )
        if not json_out.exists():
            return [], list(new_ids)
        base_failed = set(parse_vitest_json(json_out, base_comp)["failed_ids"])
        pre_existing = [tid for tid in new_ids if tid in base_failed]
        regressions = [tid for tid in new_ids if tid not in base_failed]
        return pre_existing, regressions

    wt_venv = wt_comp / ".venv"
    base_venv = base_comp / ".venv"
    if wt_venv.exists() and not base_venv.exists() and _files_identical(wt_comp / "uv.lock", base_comp / "uv.lock"):
        os.symlink(wt_venv, base_venv)
    elif not base_venv.exists():
        run_cmd(["uv", "sync"], base_comp, timeout=timeout, log_file=log_file)

    existing_nodes = [nid for nid in new_ids if (base_comp / nid.split("::", 1)[0]).exists()]
    if not existing_nodes:
        return [], list(new_ids)
    junit_out = tmp_dir / f"baseline-{component}-junit.xml"
    proc = run_cmd(
        ["uv", "run", "pytest", *existing_nodes, "--tb=no", "-q", "-r", "fE", f"--junitxml={junit_out}"],
        base_comp,
        timeout=timeout,
        log_file=log_file,
    )
    base_failed = set(parse_pytest_results(proc.stdout, proc.stderr, junit_out, proc.returncode)["failed_ids"])
    pre_existing = [nid for nid in new_ids if nid in base_failed]
    regressions = [nid for nid in new_ids if nid not in base_failed]
    return pre_existing, regressions


def _render_python_ts_verify_md(
    verdict: str,
    head_sha: str,
    base: str,
    elapsed: int,
    results: list[dict[str, Any]],
    all_regressions: list[str],
    all_pre_existing: list[str],
    all_known: list[str],
    pre_check_failures: list[str],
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
    if results:
        lines.extend(["", "## Components"])
    for r in results:
        lines.append(f"### {r['component']}")
        for pc in r["pre_checks"]:
            if pc.get("timed_out"):
                st = "FAIL (TIMEOUT)"
            elif pc["exit_code"] == 0:
                st = "PASS"
            else:
                st = f"FAIL (exit {pc['exit_code']})"
            lines.append(f"- `{pc['command']}` → {st}")
            if pc["output"]:
                lines.append("```\n" + pc["output"] + "\n```")
        t_suffix = " [TIMEOUT]" if r.get("timed_out") else ""
        detail = (
            f" (known: {len(r['known'])}, baseline-unlisted: {len(r['pre_existing_unlisted'])}, regressions: {len(r['regressions'])})"
            if r["failed_ids"]
            else ""
        )
        lines.append(
            f"- `{r['test_command']}` → {r['passed']} passed / {r['failed']} failed / {r['skipped']} skipped{detail}{t_suffix}"
        )
        if r["raw_tail"]:
            lines.append("```\n" + r["raw_tail"] + "\n```")

    if pre_check_failures:
        lines.extend(["", "## Check / runner errors"])
        lines.extend(f"- {err}" for err in pre_check_failures)
    if all_regressions:
        lines.extend(["", "## Regressions (MUST FIX)"])
        lines.extend(f"- `{reg}`" for reg in all_regressions)
    if all_pre_existing:
        lines.extend(["", "## Pre-existing failures (also failed on base, unlisted in known-failures.txt)"])
        lines.extend(f"- `{p}`" for p in all_pre_existing)
    if all_known:
        lines.extend(["", f"## Known failures matched ({len(all_known)})"])
        lines.extend(f"- `{k}`" for k in all_known)

    if any(r.get("timed_out") or any(pc.get("timed_out") for pc in r["pre_checks"]) for r in results) and verify_log.exists():
        tail_lines = verify_log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
        lines.extend(["", "## Last 40 lines of verify.log", "```", *tail_lines, "```"])

    return "\n".join(lines) + "\n"


def run_python_ts_verify(
    root: Path,
    job_id: str,
    worktree: Path,
    base_override: str | None = None,
    components_override: list[str] | None = None,
    no_baseline: bool = False,
    pytest_workers: str | None = None,
    vitest_workers: str | None = None,
    timeout: int = 900,
    project_slug: str | None = None,
    standalone_out: Path | None = None,
    allow_uncapped_workers: bool = False,
) -> dict[str, Any]:
    from factory_kit.workflow import git_diff_files, git_output, load_known_entries, sync_repo_to_db

    store = RepoBoardStore(root, project_slug=project_slug or root.name)
    if standalone_out is None:
        store.get_job(job_id)
    policy = load_repo_policy(store.root, stack_hint="python-ts")
    verify_cfg = policy.get("verify") or {}
    base = base_override or policy["base_branch"]
    configured_components = [str(c).strip() for c in (verify_cfg.get("components") or []) if str(c).strip()] or None
    if allow_uncapped_workers and vitest_workers is not None:
        eff_vitest_workers, vitest_clamped = str(vitest_workers).strip() or "50%", False
    else:
        eff_vitest_workers, vitest_clamped = _resolve_capped_workers(
            vitest_workers,
            verify_cfg.get("vitest_workers"),
            default="50%",
        )
    if allow_uncapped_workers and pytest_workers is not None:
        eff_pytest_workers, pytest_clamped = str(pytest_workers).strip() or None, False
    else:
        eff_pytest_workers, pytest_clamped = _resolve_capped_workers(
            pytest_workers,
            verify_cfg.get("pytest_workers"),
            default=None,
        )
    sequential_components = bool(verify_cfg.get("sequential_components", True))
    eff_pre_check_timeout = int(verify_cfg["pre_check_timeout"]) if verify_cfg.get("pre_check_timeout") else None
    wt = worktree.expanduser().resolve()
    kf_path = store.factory_dir / "known-failures.txt"

    started = time.monotonic()
    head_sha = git_output(wt, ["rev-parse", "HEAD"])
    if components_override:
        components = [c.strip() for c in components_override if c.strip()]
    else:
        changed = git_diff_files(wt, f"{base}...HEAD")
        components = _detect_py_ts_components(changed, configured=configured_components)

    job_dir = standalone_out.expanduser().resolve() if standalone_out is not None else (store.factory_dir / "jobs" / job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    verify_path = job_dir / "verify.md"
    verify_log = job_dir / "verify.log"

    if not components:
        elapsed = int(time.monotonic() - started)
        atomic_write_text(
            verify_path,
            f"VERDICT: PASS\n\nVerified commit `{head_sha}` in {elapsed}s.\n\nNo testable component directories touched (docs/config only).\n",
        )
        summary = {
            "status": "PASS",
            "head_sha": head_sha,
            "regressions": [],
            "known_failures": 0,
            "pre_existing_unlisted": [],
            "pre_check_failures": [],
            "duration_seconds": elapsed,
        }
        if standalone_out is not None:
            atomic_write_text(job_dir / "verify-summary.json", json.dumps(summary, indent=2) + "\n")
        else:
            store.update_job(job_id, lambda j: {**j, "verify": summary, "updated": utc_now_iso()})
            store.emit_event(job_id, "verify.completed", summary)
            sync_repo_to_db(store.root)
        return {"job_id": job_id, **summary, "verify_file": str(verify_path)}

    runnable = [c for c in components if (wt / c).exists()]
    run_parallel = (not sequential_components) and len(runnable) > 1
    comp_logs = (
        {c: job_dir / f"verify-{c}.log" for c in runnable}
        if run_parallel
        else {c: verify_log for c in runnable}
    )

    if run_parallel:
        live_logs_desc = ", ".join(f"{c}: `{comp_logs[c].name}`" for c in runnable)
        initial_note = (
            f"Started at {utc_now_iso()} (pid {os.getpid()}). "
            f"Running in parallel: {', '.join(runnable)} (live logs: {live_logs_desc})."
        )
    elif len(runnable) > 1:
        initial_note = (
            f"Started at {utc_now_iso()} (pid {os.getpid()}). "
            f"Running sequentially: {', '.join(runnable)}."
        )
    else:
        initial_note = f"Started at {utc_now_iso()} (pid {os.getpid()}). Running: {', '.join(runnable or components)}."

    clamp_notes: list[str] = []
    if pytest_clamped:
        clamp_notes.append(
            f"[verify] clamped --pytest-workers {pytest_workers} -> {eff_pytest_workers} (factory/config.json cap)\n"
        )
    if vitest_clamped:
        clamp_notes.append(
            f"[verify] clamped --vitest-workers {vitest_workers} -> {eff_vitest_workers} (factory/config.json cap)\n"
        )
    atomic_write_text(
        verify_log,
        f"verify started at {utc_now_iso()} (pid={os.getpid()}) commit={head_sha} components={','.join(components)}\n"
        + "".join(clamp_notes),
    )
    atomic_write_text(
        verify_path,
        _render_python_ts_verify_md(
            verdict="RUNNING",
            head_sha=head_sha,
            base=base,
            elapsed=0,
            results=[],
            all_regressions=[],
            all_pre_existing=[],
            all_known=[],
            pre_check_failures=[],
            verify_log=verify_log,
            in_progress_note=initial_note,
        ),
    )

    results: list[dict[str, Any]] = []
    all_known: list[str] = []
    all_pre_existing: list[str] = []
    all_regressions: list[str] = []
    pre_check_failures: list[str] = []

    with _verify_pid_guard(job_dir), tempfile.TemporaryDirectory(prefix=f"verify-{job_id}-") as tmp_str:
        tmp_dir = Path(tmp_str)
        pending_baseline: list[tuple[str, list[str]]] = []
        results_by_comp: dict[str, dict[str, Any]] = {}
        remaining = list(runnable)
        lock = threading.Lock()

        def record_component_result(comp: str, res: dict[str, Any]) -> None:
            known_entries = load_known_entries(kf_path, comp)
            with lock:
                for pc in res["pre_checks"]:
                    if pc.get("timed_out"):
                        pre_check_failures.append(f"{comp} {pc['name']} timed out")
                    elif pc["exit_code"] != 0:
                        pre_check_failures.append(f"{comp} {pc['name']} (exit {pc['exit_code']})")
                if res.get("timed_out"):
                    pre_check_failures.append(f"{comp} test suite timed out after {timeout}s")
                elif res["collection_or_runtime_error"]:
                    pre_check_failures.append(f"{comp} test runner exited {res['test_exit_code']} with no parsed failures")

                comp_known = [fid for fid in res["failed_ids"] if fid in known_entries]
                comp_new = [fid for fid in res["failed_ids"] if fid not in known_entries]
                res["known"] = comp_known
                res["new"] = comp_new
                res["pre_existing_unlisted"] = []
                res["regressions"] = []
                all_known.extend(f"{comp}: {k}" for k in comp_known)
                results_by_comp[comp] = res
                if comp in remaining:
                    remaining.remove(comp)

                if comp_new:
                    if no_baseline:
                        res["regressions"] = comp_new
                        all_regressions.extend(f"{comp}: {r}" for r in comp_new)
                    else:
                        pending_baseline.append((comp, comp_new))

                done_list = [c for c in runnable if c in results_by_comp]
                ordered_results = [results_by_comp[c] for c in done_list]
                if len(runnable) > 1:
                    with verify_log.open("a", encoding="utf-8", errors="replace") as vfh:
                        vfh.write(
                            f"[{utc_now_iso()}] Finished {comp}: {res['passed']} passed / {res['failed']} failed / {res['skipped']} skipped\n"
                        )
                if remaining:
                    if len(runnable) > 1:
                        rem_desc = ", ".join(f"{c} (`{comp_logs[c].name}`)" for c in remaining)
                        note = f"Completed {', '.join(done_list)}. Still running: {rem_desc}..."
                    else:
                        note = f"Completed {', '.join(done_list)}. Continuing..."
                else:
                    note = f"Completed {', '.join(done_list)}. Finalizing..."

                atomic_write_text(
                    verify_path,
                    _render_python_ts_verify_md(
                        verdict="RUNNING",
                        head_sha=head_sha,
                        base=base,
                        elapsed=int(time.monotonic() - started),
                        results=ordered_results,
                        all_regressions=all_regressions,
                        all_pre_existing=all_pre_existing,
                        all_known=all_known,
                        pre_check_failures=pre_check_failures,
                        verify_log=verify_log,
                        in_progress_note=note,
                    ),
                )

        if "frontend" in runnable:
            _prepare_frontend_node_modules(store.root / "frontend", wt / "frontend", log_file=verify_log)

        if not run_parallel:
            for comp in runnable:
                res = _run_py_ts_component_suite(
                    comp,
                    wt / comp,
                    tmp_dir,
                    pytest_workers=eff_pytest_workers,
                    vitest_workers=eff_vitest_workers,
                    timeout=timeout,
                    pre_check_timeout=eff_pre_check_timeout,
                    log_file=comp_logs[comp],
                )
                record_component_result(comp, res)
        else:
            for comp in runnable:
                atomic_write_text(
                    comp_logs[comp],
                    f"verify ({comp}) started at {utc_now_iso()} (pid={os.getpid()}) commit={head_sha}\n",
                )
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(runnable)) as executor:
                future_to_comp = {
                    executor.submit(
                        _run_py_ts_component_suite,
                        comp,
                        wt / comp,
                        tmp_dir,
                        pytest_workers=eff_pytest_workers,
                        vitest_workers=eff_vitest_workers,
                        timeout=timeout,
                        pre_check_timeout=eff_pre_check_timeout,
                        log_file=comp_logs[comp],
                    ): comp
                    for comp in runnable
                }
                for fut in concurrent.futures.as_completed(future_to_comp):
                    comp = future_to_comp[fut]
                    record_component_result(comp, fut.result())

            with verify_log.open("a", encoding="utf-8", errors="replace") as vfh:
                for comp in runnable:
                    clog = comp_logs[comp]
                    if clog.exists():
                        vfh.write(f"\n=== [COMPONENT LOG: {comp}] ({clog.name}) ===\n")
                        vfh.write(clog.read_text(encoding="utf-8", errors="replace"))

        results = [results_by_comp[c] for c in runnable if c in results_by_comp]

        if pending_baseline:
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
                for comp, comp_new in pending_baseline:
                    pre_ex, regs = _baseline_recheck_py_ts(
                        comp,
                        baseline_wt,
                        wt,
                        comp_new,
                        tmp_dir,
                        vitest_workers=eff_vitest_workers,
                        timeout=timeout,
                        log_file=verify_log,
                    )
                    target_res = next(r for r in results if r["component"] == comp)
                    target_res["pre_existing_unlisted"] = pre_ex
                    target_res["regressions"] = regs
                    all_pre_existing.extend(f"{comp}: {p}" for p in pre_ex)
                    all_regressions.extend(f"{comp}: {r}" for r in regs)
            finally:
                if baseline_wt.exists():
                    subprocess.run(
                        ["git", "-C", str(store.root), "worktree", "remove", "--force", str(baseline_wt)],
                        capture_output=True,
                        text=True,
                    )

    elapsed = int(time.monotonic() - started)
    status = "PASS" if (not pre_check_failures and not all_regressions) else "FAIL"

    atomic_write_text(
        verify_path,
        _render_python_ts_verify_md(
            verdict=status,
            head_sha=head_sha,
            base=base,
            elapsed=elapsed,
            results=results,
            all_regressions=all_regressions,
            all_pre_existing=all_pre_existing,
            all_known=all_known,
            pre_check_failures=pre_check_failures,
            verify_log=verify_log,
        ),
    )

    summary = {
        "status": status,
        "head_sha": head_sha,
        "regressions": all_regressions,
        "known_failures": len(all_known),
        "pre_existing_unlisted": all_pre_existing,
        "pre_check_failures": pre_check_failures,
        "duration_seconds": elapsed,
    }
    if standalone_out is not None:
        atomic_write_text(job_dir / "verify-summary.json", json.dumps(summary, indent=2) + "\n")
    else:
        store.update_job(job_id, lambda j: {**j, "verify": summary, "updated": utc_now_iso()})
        store.emit_event(job_id, "verify.completed", summary)
        sync_repo_to_db(store.root)
    return {"job_id": job_id, **summary, "verify_file": str(verify_path), "verify_log": str(verify_log)}
