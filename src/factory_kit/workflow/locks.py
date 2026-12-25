"""Singleton local app lock, Playwright storageState checks, and auth refresh."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import signal
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from factory_kit.config import load_repo_config, utc_now_iso
from factory_kit.ingest import atomic_write_text, parse_iso
from factory_kit.workflow.lifecycle import _load_store


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        return True


@contextmanager
def _file_flock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def workflow_check_evidence_ready(root: Path) -> dict[str, Any]:
    cfg = load_repo_config(root)
    storage_map = cfg.get("evidence", {}).get("storageState", {})
    if not isinstance(storage_map, dict):
        return {
            "ready": False,
            "valid_roles": [],
            "invalid_roles": {"_config": "evidence.storageState is not an object"},
        }

    valid_roles: list[str] = []
    invalid_roles: dict[str, str] = {}
    for role, raw_path in storage_map.items():
        if not isinstance(raw_path, str) or not raw_path.strip():
            invalid_roles[str(role)] = "empty path"
            continue
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = (root / candidate).resolve()
        if not candidate.exists():
            invalid_roles[str(role)] = f"missing file: {raw_path}"
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            invalid_roles[str(role)] = f"invalid JSON: {exc}"
            continue
        if not isinstance(data, dict):
            invalid_roles[str(role)] = "storageState is not a JSON object"
            continue
        cookies = data.get("cookies")
        origins = data.get("origins")
        has_cookies = isinstance(cookies, list) and len(cookies) > 0
        has_origins = isinstance(origins, list) and len(origins) > 0
        if not has_cookies and not has_origins:
            invalid_roles[str(role)] = f"empty session (no cookies or origins): {raw_path}"
            continue
        valid_roles.append(str(role))

    return {
        "ready": len(valid_roles) > 0,
        "valid_roles": valid_roles,
        "invalid_roles": invalid_roles,
    }


def workflow_lock_acquire(
    root: Path,
    job_id: str,
    agent: str,
    owner_pid: int | None = None,
    stale_seconds: int = 3600,
) -> tuple[int, dict[str, Any]]:
    store = _load_store(root)
    app_lock_path = store.factory_dir / "app.lock"
    flock_path = store.factory_dir / ".app.lock.flock"
    now = utc_now_iso()
    now_dt = parse_iso(now)
    reclaimed_from: dict[str, Any] | None = None

    with _file_flock(flock_path):
        if app_lock_path.exists():
            try:
                existing = json.loads(app_lock_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}

            if existing.get("job") and existing.get("job") != job_id:
                pids: list[int] = []
                if isinstance(existing.get("owner_pid"), int):
                    pids.append(existing["owner_pid"])
                for p in existing.get("server_pids", []):
                    if isinstance(p, int):
                        pids.append(p)
                live_pids = [p for p in pids if is_pid_alive(p)]
                since_dt = parse_iso(str(existing.get("since", "")))
                age = (now_dt - since_dt).total_seconds() if (now_dt and since_dt) else 0
                if live_pids:
                    return 2, {"locked": False, "holder": existing, "live_pids": live_pids}
                if not live_pids or age > stale_seconds:
                    reclaimed_from = existing

        lock_payload = {
            "job": job_id,
            "agent": agent,
            "owner_pid": owner_pid if owner_pid is not None else os.getppid(),
            "server_pids": [],
            "since": now,
        }
        atomic_write_text(app_lock_path, json.dumps(lock_payload, indent=2) + "\n")

    store.emit_event(job_id, "lock.acquired", {"agent": agent, "reclaimed_from": reclaimed_from})
    out: dict[str, Any] = {"locked": True, "lock": lock_payload}
    if reclaimed_from is not None:
        out["reclaimed_from"] = reclaimed_from
    return 0, out


def workflow_lock_record_pids(root: Path, job_id: str, pids: list[int]) -> dict[str, Any]:
    store = _load_store(root)
    app_lock_path = store.factory_dir / "app.lock"
    flock_path = store.factory_dir / ".app.lock.flock"

    with _file_flock(flock_path):
        if not app_lock_path.exists():
            raise FileNotFoundError("factory/app.lock does not exist")
        existing = json.loads(app_lock_path.read_text(encoding="utf-8"))
        if existing.get("job") != job_id:
            raise PermissionError(f"Lock is held by '{existing.get('job')}', not '{job_id}'")
        merged = sorted(set(int(p) for p in existing.get("server_pids", [])) | set(pids))
        existing["server_pids"] = merged
        atomic_write_text(app_lock_path, json.dumps(existing, indent=2) + "\n")

    return {"job": job_id, "server_pids": merged}


def workflow_lock_release(
    root: Path,
    job_id: str,
    kill_servers: bool = False,
    force: bool = False,
) -> tuple[int, dict[str, Any]]:
    store = _load_store(root)
    app_lock_path = store.factory_dir / "app.lock"
    flock_path = store.factory_dir / ".app.lock.flock"
    killed: list[int] = []

    with _file_flock(flock_path):
        if not app_lock_path.exists():
            return 0, {"released": True, "already_absent": True, "killed_pids": []}
        try:
            existing = json.loads(app_lock_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = {}

        holder = existing.get("job")
        if holder and holder != job_id and not force:
            return 2, {"released": False, "error": f"Lock held by '{holder}'"}

        if kill_servers:
            pids = [int(p) for p in existing.get("server_pids", []) if isinstance(p, int) and is_pid_alive(p)]
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            deadline = time.monotonic() + 2.0
            while pids and time.monotonic() < deadline:
                if not any(is_pid_alive(p) for p in pids):
                    break
                time.sleep(0.1)
            for pid in pids:
                if is_pid_alive(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
                killed.append(pid)

        app_lock_path.unlink(missing_ok=True)

    store.emit_event(job_id, "lock.released", {"killed_pids": killed})
    return 0, {"released": True, "already_absent": False, "killed_pids": killed}


def workflow_auth_refresh(
    root: Path,
    role: str,
    base_url: str,
    out_path_arg: str | None = None,
) -> tuple[int, dict[str, Any]]:
    store = _load_store(root)
    role_clean = role.strip()
    if not role_clean:
        raise ValueError("Role cannot be empty")

    sessions_dir = store.factory_dir / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(sessions_dir, 0o700)

    out_path = Path(out_path_arg).expanduser().resolve() if out_path_arg else (sessions_dir / f"{role_clean}.storage.json")
    helper = store.factory_dir / "auth-refresh.mjs"
    if not helper.exists():
        raise FileNotFoundError(f"Missing helper: {helper}")

    proc = subprocess.run(
        ["node", str(helper), "--base-url", base_url, "--out", str(out_path)],
        cwd=str(store.root),
    )
    if proc.returncode != 0:
        return proc.returncode, {"ready": False, "exit_code": proc.returncode}
    if not out_path.exists():
        raise FileNotFoundError(f"Auth helper exited 0 but did not create {out_path}")

    os.chmod(out_path, 0o600)
    data = json.loads(out_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not (data.get("cookies") or data.get("origins")):
        raise ValueError(f"Saved storageState at {out_path} has no cookies or origins")

    try:
        stored_rel = out_path.relative_to(store.root).as_posix()
    except ValueError:
        stored_rel = str(out_path)

    cfg_path = store.factory_dir / "config.json"
    cfg = load_repo_config(store.root)
    cfg.setdefault("evidence", {}).setdefault("storageState", {})[role_clean] = stored_rel
    atomic_write_text(cfg_path, json.dumps(cfg, indent=2) + "\n")

    return 0, {"role": role_clean, "storage_state": stored_rel, "ready": True}
