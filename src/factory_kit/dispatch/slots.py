"""Cross-repo global dispatch worker slot queue using kernel fcntl.flock."""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from factory_kit.config import get_dispatch_config, get_home_dir, get_machines_config, utc_now_iso


def get_dispatch_slots_dir(machine: str | None = None) -> Path:
    base = get_home_dir() / "dispatch-slots"
    if machine:
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(machine).strip()).strip("-") or "remote"
        return base / f"machine-{safe}"
    return base


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_slots_state_unlocked(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"active": [], "queued": []}
    try:
        raw = state_path.read_text(encoding="utf-8").strip()
        data = json.loads(raw) if raw else {}
    except (OSError, json.JSONDecodeError):
        return {"active": [], "queued": []}
    active = [e for e in (data.get("active") or []) if isinstance(e, dict) and _pid_alive(int(e.get("pid") or 0))]
    queued = [e for e in (data.get("queued") or []) if isinstance(e, dict) and _pid_alive(int(e.get("pid") or 0))]
    return {"active": active, "queued": queued}


def _mutate_slots_state(slots_dir: Path, fn: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    slots_dir.mkdir(parents=True, exist_ok=True)
    lock_path = slots_dir / "state.lock"
    state_path = slots_dir / "state.json"
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            cur = _read_slots_state_unlocked(state_path)
            nxt = fn(cur)
            tmp = state_path.with_name(f".state.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(nxt, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, state_path)
            return nxt
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def get_dispatch_queue_state(machine: str | None = None) -> dict[str, Any]:
    try:
        if machine:
            m_cfg = get_machines_config().get(machine) or {}
            max_workers = max(1, int(m_cfg.get("dispatch_max_workers") or 2))
        else:
            cfg = get_dispatch_config()
            max_workers = max(1, int(cfg.get("max_active_workers") or 2))
    except Exception:
        max_workers = 2
    state_path = get_dispatch_slots_dir(machine=machine) / "state.json"
    try:
        if not state_path.exists():
            return {"machine": machine, "max_active_workers": max_workers, "active": [], "queued": []}
        data = _read_slots_state_unlocked(state_path)
        return {
            "machine": machine,
            "max_active_workers": max_workers,
            "active": data["active"],
            "queued": data["queued"],
        }
    except OSError:
        return {"machine": machine, "max_active_workers": max_workers, "active": [], "queued": []}


@contextmanager
def acquire_dispatch_slot(
    project_slug: str,
    job_id: str,
    role: str,
    runtime_id: str,
    *,
    machine: str | None = None,
    max_active_workers: int | None = None,
    poll_ms: int | None = None,
) -> Iterator[int | None]:
    """Acquire one of N Herdr dispatch worker slots (isolated per machine) using kernel fcntl.flock."""

    def _limits(prev_max: int = 2, prev_poll: float = 1.0) -> tuple[int, float]:
        if max_active_workers is not None and poll_ms is not None:
            return max(1, int(max_active_workers)), max(0.05, int(poll_ms) / 1000.0)
        try:
            cfg = get_dispatch_config()
            if machine:
                m_cfg = get_machines_config().get(machine) or {}
                default_workers = int(m_cfg.get("dispatch_max_workers") or 2)
            else:
                default_workers = int(cfg.get("max_active_workers") or 2)
        except Exception:
            return prev_max, prev_poll
        m = max(1, int(max_active_workers if max_active_workers is not None else default_workers))
        p = max(0.05, int(poll_ms if poll_ms is not None else (cfg.get("queue_poll_ms") or 1000)) / 1000.0)
        return m, p

    slots_count, poll_s = _limits()
    slots_dir = get_dispatch_slots_dir(machine=machine)
    token = secrets.token_hex(6)
    pid = os.getpid()
    queued_at = utc_now_iso()

    try:
        slots_dir.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        yield None
        return

    acquired_fh = None
    acquired_slot: int | None = None
    registered_queued = False
    last_log_ts = 0.0

    try:
        while True:
            slots_count, poll_s = _limits(slots_count, poll_s)
            for idx in range(slots_count):
                slot_path = slots_dir / f"slot-{idx}.lock"
                fh = slot_path.open("a+", encoding="utf-8")
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired_fh = fh
                    acquired_slot = idx
                    break
                except BlockingIOError:
                    fh.close()
                except PermissionError:
                    fh.close()
                    yield None
                    return

            if acquired_slot is not None:
                break

            if not registered_queued:
                registered_queued = True

                def _add_queued(st: dict[str, Any]) -> dict[str, Any]:
                    st["queued"] = [e for e in st["queued"] if e.get("token") != token]
                    st["queued"].append(
                        {
                            "token": token,
                            "project": project_slug,
                            "job_id": job_id,
                            "role": role,
                            "runtime": runtime_id,
                            "pid": pid,
                            "queued_at": queued_at,
                        }
                    )
                    return st

                _mutate_slots_state(slots_dir, _add_queued)

            now_m = time.monotonic()
            if now_m - last_log_ts >= 15.0:
                last_log_ts = now_m
                st = get_dispatch_queue_state(machine=machine)
                holders = ", ".join(f"{e.get('job_id')}:{e.get('role')}" for e in st["active"]) or "another worker"
                target_label = f"remote '{machine}'" if machine else "local"
                print(
                    f"[dispatch-queue] Waiting for {target_label} worker slot (max={slots_count}, active: {holders})",
                    file=sys.stderr,
                    flush=True,
                )
            time.sleep(poll_s)

        started_at = utc_now_iso()

        def _mark_active(st: dict[str, Any]) -> dict[str, Any]:
            st["queued"] = [e for e in st["queued"] if e.get("token") != token]
            st["active"] = [e for e in st["active"] if e.get("token") != token]
            st["active"].append(
                {
                    "token": token,
                    "project": project_slug,
                    "job_id": job_id,
                    "role": role,
                    "runtime": runtime_id,
                    "pid": pid,
                    "slot": acquired_slot,
                    "queued_at": queued_at,
                    "started_at": started_at,
                }
            )
            return st

        _mutate_slots_state(slots_dir, _mark_active)
        yield acquired_slot
    finally:
        try:
            def _remove(st: dict[str, Any]) -> dict[str, Any]:
                st["queued"] = [e for e in st["queued"] if e.get("token") != token]
                st["active"] = [e for e in st["active"] if e.get("token") != token]
                return st

            _mutate_slots_state(slots_dir, _remove)
        except OSError:
            pass
        if acquired_fh is not None:
            try:
                fcntl.flock(acquired_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                acquired_fh.close()
            except OSError:
                pass
