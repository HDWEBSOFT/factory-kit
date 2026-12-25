"""Cross-repo Global Verify Queue using kernel-managed fcntl.flock slots."""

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

from factory_kit.config import get_home_dir, get_machines_config, get_verify_queue_config, utc_now_iso


def get_verify_slots_dir(machine: str | None = None) -> Path:
    base = get_home_dir() / "verify-slots"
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


def _read_state_unlocked(state_path: Path) -> dict[str, Any]:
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


def _write_state_unlocked(state_path: Path, data: dict[str, Any]) -> None:
    tmp = state_path.with_name(f".state.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)


def _mutate_state(slots_dir: Path, fn: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    slots_dir.mkdir(parents=True, exist_ok=True)
    lock_path = slots_dir / "state.lock"
    state_path = slots_dir / "state.json"
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            cur = _read_state_unlocked(state_path)
            nxt = fn(cur)
            _write_state_unlocked(state_path, nxt)
            return nxt
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def get_verify_queue_state(machine: str | None = None) -> dict[str, Any]:
    max_concurrent = 1
    try:
        if machine:
            m_cfg = get_machines_config().get(machine) or {}
            max_concurrent = max(1, int(m_cfg.get("verify_max_concurrent") or 2))
        else:
            cfg = get_verify_queue_config()
            max_concurrent = max(1, int(cfg.get("max_concurrent") or 1))
    except Exception:
        max_concurrent = 2 if machine else 1
    slots_dir = get_verify_slots_dir(machine=machine)
    state_path = slots_dir / "state.json"
    try:
        if not state_path.exists():
            return {"machine": machine, "max_concurrent": max_concurrent, "active": [], "queued": []}
        data = _read_state_unlocked(state_path)
        return {
            "machine": machine,
            "max_concurrent": max_concurrent,
            "active": data["active"],
            "queued": data["queued"],
        }
    except OSError:
        return {"machine": machine, "max_concurrent": max_concurrent, "active": [], "queued": []}


@contextmanager
def acquire_verify_slot(
    project_slug: str,
    job_id: str,
    worktree: Path | str,
    *,
    machine: str | None = None,
    max_concurrent: int | None = None,
    poll_ms: int | None = None,
    on_wait: Callable[[list[dict[str, Any]]], None] | None = None,
) -> Iterator[int | None]:
    """Acquire one of N global verify slots (isolated per machine) using fcntl.flock.

    Falls back cleanly (yielding None) if ~/.factory-kit/verify-slots is not writable
    in a restricted sandbox environment.
    """
    def _resolve_limits(prev_slots: int = 1, prev_poll_s: float = 1.0) -> tuple[int, float]:
        if max_concurrent is not None and poll_ms is not None:
            return max(1, int(max_concurrent)), max(0.05, int(poll_ms) / 1000.0)
        try:
            cfg = get_verify_queue_config()
            if machine:
                m_cfg = get_machines_config().get(machine) or {}
                default_slots = int(m_cfg.get("verify_max_concurrent") or 2)
            else:
                default_slots = int(cfg.get("max_concurrent") or 1)
        except Exception:
            return prev_slots, prev_poll_s
        resolved_slots = max(
            1,
            int(max_concurrent if max_concurrent is not None else default_slots),
        )
        resolved_poll_s = max(
            0.05,
            int(poll_ms if poll_ms is not None else (cfg.get("queue_poll_ms") or 1000)) / 1000.0,
        )
        return resolved_slots, resolved_poll_s

    slots_count, poll_s = _resolve_limits()
    slots_dir = get_verify_slots_dir(machine=machine)
    token = secrets.token_hex(6)
    pid = os.getpid()
    queued_at = utc_now_iso()
    wt_str = str(worktree)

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
            slots_count, poll_s = _resolve_limits(slots_count, poll_s)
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
                            "worktree": wt_str,
                            "pid": pid,
                            "queued_at": queued_at,
                        }
                    )
                    return st

                cur_state = _mutate_state(slots_dir, _add_queued)
                if on_wait is not None:
                    on_wait(cur_state.get("active", []))

            now_m = time.monotonic()
            if now_m - last_log_ts >= 15.0:
                last_log_ts = now_m
                st = get_verify_queue_state(machine=machine)
                holders = ", ".join(f"{e.get('project')}/{e.get('job_id')}" for e in st["active"]) or "another verify"
                target_label = f"remote '{machine}'" if machine else "global"
                print(
                    f"[verify-queue] Waiting for {target_label} verify slot (max={slots_count}, active: {holders})",
                    file=sys.stderr,
                    flush=True,
                )
            time.sleep(poll_s)

        # Promote from queued -> active
        started_at = utc_now_iso()

        def _mark_active(st: dict[str, Any]) -> dict[str, Any]:
            st["queued"] = [e for e in st["queued"] if e.get("token") != token]
            st["active"] = [e for e in st["active"] if e.get("token") != token]
            st["active"].append(
                {
                    "token": token,
                    "project": project_slug,
                    "job_id": job_id,
                    "worktree": wt_str,
                    "pid": pid,
                    "slot": acquired_slot,
                    "queued_at": queued_at,
                    "started_at": started_at,
                }
            )
            return st

        try:
            _mutate_state(slots_dir, _mark_active)
        except OSError:
            pass

        yield acquired_slot
    finally:
        def _cleanup(st: dict[str, Any]) -> dict[str, Any]:
            st["queued"] = [e for e in st["queued"] if e.get("token") != token]
            st["active"] = [e for e in st["active"] if e.get("token") != token]
            return st

        try:
            _mutate_state(slots_dir, _cleanup)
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
