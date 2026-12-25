"""Shared process runner, PID guard, worker capping, and worktree prep helpers for verify adapters."""

from __future__ import annotations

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
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from factory_kit.config import utc_now_iso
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

FRONTEND_LOCKFILES = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
)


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
    env: dict[str, str] | None = None,
) -> CmdResult:
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh_ctx = log_file.open("a+", encoding="utf-8", errors="replace")
    else:
        fh_ctx = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")

    cmd_label = cmd if isinstance(cmd, str) else " ".join(cmd)
    proc_env: dict[str, str] | None = None
    if env:
        proc_env = {**os.environ, **{str(k): str(v) for k, v in env.items()}}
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
            env=proc_env,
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
    """Populate a worktree's node_modules from the main checkout when lockfiles match.

    Prefers copy-on-write directory clones (`cp -cR` on macOS APFS, `cp --reflink=always -a` on
    Linux) so tools that check `isDirectory()` see a real directory, falling back to a symlink.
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


def _copy_env_file_if_missing(src_dir: Path, dst_dir: Path) -> None:
    src_env = src_dir / ".env"
    dst_env = dst_dir / ".env"
    if src_env.is_file() and dst_dir.is_dir() and not dst_env.exists():
        try:
            shutil.copy2(src_env, dst_env)
        except OSError:
            pass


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
    """Resolve worker count, capping any CLI override at the repo's configured ceiling."""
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


def _resolve_component_always_include(verify_cfg: dict[str, Any], comp: str) -> list[str]:
    raw = verify_cfg.get("affected_always_include")
    if isinstance(raw, dict):
        items = raw.get(comp)
        if isinstance(items, list):
            return [str(x).strip() for x in items if str(x).strip()]
        return []
    if isinstance(raw, list) and comp != "frontend":
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def _resolve_component_scope(
    verify_cfg: dict[str, Any],
    comp: str,
    scope_override: str | None,
) -> str:
    if scope_override:
        return "affected" if scope_override.strip().lower() == "affected" else "full"
    comp_specific = verify_cfg.get(f"{comp}_scope")
    if isinstance(comp_specific, str) and comp_specific.strip():
        return "affected" if comp_specific.strip().lower() == "affected" else "full"
    raw = str(verify_cfg.get("scope") or "full").strip().lower()
    return "affected" if raw == "affected" else "full"


def persist_verify_summary(
    store: RepoBoardStore,
    job_id: str,
    job_dir: Path,
    summary: dict[str, Any],
    *,
    standalone_out: Path | None,
) -> None:
    """Persist verify summary either to standalone JSON or into repo board.json + DB."""
    from factory_kit.workflow import sync_repo_to_db

    if standalone_out is not None:
        atomic_write_text(job_dir / "verify-summary.json", json.dumps(summary, indent=2) + "\n")
    else:
        store.update_job(job_id, lambda j: {**j, "verify": summary, "updated": utc_now_iso()})
        store.emit_event(job_id, "verify.completed", summary)
        sync_repo_to_db(store.root)


def fail_verify_on_diff_error(
    store: RepoBoardStore,
    job_id: str,
    job_dir: Path,
    verify_path: Path,
    verify_log: Path,
    *,
    head_sha: str,
    base: str,
    scope: str,
    started: float,
    err_msg: str,
    standalone_out: Path | None,
    error_field: str = "pre_check_failures",
    heading: str = "Check / runner errors",
) -> dict[str, Any]:
    """Write a loud VERDICT: FAIL report when git diff fails (never fall back to changed=[] -> PASS)."""
    elapsed = int(time.monotonic() - started)
    atomic_write_text(verify_log, f"verify failed at {utc_now_iso()} commit={head_sha}: {err_msg}\n")
    atomic_write_text(
        verify_path,
        f"VERDICT: FAIL\n\nCommit `{head_sha}` against `{base}` ({elapsed}s) | Scope: `{scope}`.\n\n## {heading}\n- {err_msg}\n",
    )
    summary: dict[str, Any] = {
        "status": "FAIL",
        "scope": scope,
        "head_sha": head_sha,
        "regressions": [],
        "known_failures": 0,
        "pre_existing_unlisted": [],
        error_field: [err_msg],
        "duration_seconds": elapsed,
    }
    persist_verify_summary(store, job_id, job_dir, summary, standalone_out=standalone_out)
    return {"job_id": job_id, **summary, "verify_file": str(verify_path), "verify_log": str(verify_log)}
