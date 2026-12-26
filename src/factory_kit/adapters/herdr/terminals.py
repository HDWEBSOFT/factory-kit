"""Herdr-core (`hc`) worker terminal lifecycle helpers for multi-runtime dispatch."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr.agents import invalidate_agents_cache
from factory_kit.adapters.herdr.core import (
    HerdrError,
    _extract_error_message,
    _parse_json_output,
    _pkg_attr,
    _require_hc_backend,
    _run_cmd,
    _run_herdr,
    resolve_herdr_app_binary,
    resolve_herdr_backend,
)

TERMINAL_NAME_MAX: int = 32  # hc accepts 1-32 characters of a-z 0-9 - _ .


def set_terminal_labels(target: str, labels: dict[str, str], *, timeout: float = 3.0) -> bool:
    """Attach key=value labels to an `hc` terminal (best-effort)."""
    if not target or not labels:
        return False
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
    if not backend or backend[0] != "hc":
        return False
    pairs = [f"{k}={v}" for k, v in labels.items() if k]
    if not pairs:
        return False
    try:
        _k, proc = _run_herdr(["label", target, *pairs], timeout=timeout)
        return proc.returncode == 0
    except HerdrError:
        return False


def get_terminal(target: str, *, timeout: float = 4.0) -> dict[str, Any]:
    """Fetch a single `hc` terminal's state and status via `hc get <target>`."""
    _require_hc_backend()
    _k, proc = _run_herdr(["get", target], timeout=timeout)
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if proc.returncode == 3 or "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)
    parsed = _parse_json_output(proc.stdout)
    if not isinstance(parsed, dict):
        raise HerdrError(f"Unexpected non-JSON output from `hc get {target}`", code="hc_parse_error", status_code=502)
    addr = str(parsed.get("address") or parsed.get("id") or target)
    fg = parsed.get("foreground") if isinstance(parsed.get("foreground"), dict) else {}
    return {
        "address": addr,
        "name": parsed.get("name"),
        "state": str(parsed.get("state") or "live").lower(),
        "status": str(parsed.get("status") or "").lower(),
        "cwd": str(fg.get("cwd") or parsed.get("cwd") or ""),
        "labels": parsed.get("labels") if isinstance(parsed.get("labels"), dict) else {},
        "first_message": parsed.get("first_message") if isinstance(parsed.get("first_message"), dict) else None,
        "raw": parsed,
    }


def job_terminal_name(prefix: str, job_id: str, suffix: str) -> str:
    """Build a terminal name that fits hc's limit by shortening only the job id.

    The suffix (random token, or role and round) keeps names distinct, so it is never cut.
    """

    def slug(value: str) -> str:
        return re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")

    prefix, job, suffix = slug(prefix), slug(job_id), slug(suffix)
    room = TERMINAL_NAME_MAX - len(prefix) - len(suffix) - 2
    if room < 1:
        raise ValueError(f"Terminal name parts are too long: {prefix!r}, {suffix!r}")
    return f"{prefix}-{job[:room].rstrip('-')}-{suffix}"


def spawn_worker_terminal(
    *,
    name: str,
    cwd: Path | str,
    argv: list[str],
    machine: str | None = None,
    labels: dict[str, str] | None = None,
    show_tab: bool = False,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Start an interactive background agent terminal in herdr-core via `hc run --bg`."""
    _require_hc_backend()
    if not argv:
        raise HerdrError("Runtime argv cannot be empty", code="invalid_argv", status_code=400)

    args = ["run", "--bg", "--name", name, "--cwd", str(cwd)]
    if machine:
        args.extend(["--on", machine])
    args.extend(argv)

    _k, proc = _run_herdr(args, timeout=timeout)
    invalidate_agents_cache()
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        raise HerdrError(msg, code=code, status_code=502)

    lookup_target = f"{machine}/{name}" if machine else name
    info: dict[str, Any]
    try:
        info = _pkg_attr("get_terminal", get_terminal)(lookup_target, timeout=5.0)
    except HerdrError:
        # Fallback: parse address token from stdout (e.g. `t12` or `vps/t12`)
        raw_out = (proc.stdout or "").strip()
        addr_guess = raw_out.split()[-1] if raw_out else lookup_target
        info = {
            "address": addr_guess,
            "name": name,
            "state": "live",
            "status": "starting",
            "cwd": str(cwd),
            "labels": {},
            "first_message": None,
            "raw": {"stdout": raw_out},
        }

    addr = str(info["address"])
    if labels:
        _pkg_attr("set_terminal_labels", set_terminal_labels)(addr, labels)
    if show_tab:
        herdr_app = _pkg_attr("resolve_herdr_app_binary", resolve_herdr_app_binary)()
        if herdr_app:
            try:
                _run_cmd([herdr_app, "do", "terminal.keep", "--terminal", addr], timeout=4.0)
            except HerdrError:
                pass
    return info


def send_terminal_text(target: str, text: str, *, force: bool = False, timeout: float = 10.0) -> dict[str, Any]:
    """Send a prompt directly to a known `hc` terminal without filtering by `list_agents`."""
    _require_hc_backend()
    clean_text = text.strip()
    if not clean_text:
        raise HerdrError("Prompt text cannot be empty", code="empty_prompt", status_code=400)
    args = ["send", "--json"]
    if force:
        args.append("--force")
    args.extend([target, clean_text])
    _k, proc = _run_herdr(args, timeout=timeout)
    invalidate_agents_cache()
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 409 if proc.returncode == 9 or "blocked" in code or "blocked" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)
    parsed = _parse_json_output(proc.stdout)
    return {"ok": True, "address": target, "response": parsed}


def wait_terminal(
    target: str,
    *,
    timeout: float = 180.0,
    output: str | None = None,
) -> dict[str, Any]:
    """Event-driven wait for a terminal via `hc wait <target>`."""
    _require_hc_backend()
    args = ["wait", target]
    if output:
        args.extend(["--output", output])
    try:
        _k, proc = _run_herdr(args, timeout=max(5.0, float(timeout)))
    except HerdrError as exc:
        if exc.code == "herdr_timeout":
            return {"ok": False, "reason": "timeout", "status": "working", "state": "live", "raw": None}
        raise
    parsed = _parse_json_output(proc.stdout)
    if isinstance(parsed, dict):
        reason = str(parsed.get("reason") or ("finished" if proc.returncode == 11 else "settled")).lower()
        status = str(parsed.get("status") or "").lower()
        state = str(parsed.get("state") or ("finished" if proc.returncode == 11 else "live")).lower()
        return {
            "ok": proc.returncode in (0, 11),
            "returncode": proc.returncode,
            "reason": reason,
            "status": status,
            "state": state,
            "raw": parsed,
        }
    return {
        "ok": proc.returncode in (0, 11),
        "returncode": proc.returncode,
        "reason": "finished" if proc.returncode == 11 else ("blocked" if proc.returncode == 9 else "settled"),
        "status": "blocked" if proc.returncode == 9 else "",
        "state": "finished" if proc.returncode == 11 else "live",
        "raw": proc.stdout.strip(),
    }


def kill_terminal(target: str, *, remove: bool = True, best_effort: bool = True, timeout: float = 5.0) -> dict[str, Any]:
    """Terminate an `hc` worker terminal (`hc kill`) and optionally remove its record (`hc rm`)."""
    _require_hc_backend()
    killed = False
    removed = False
    errors: list[str] = []

    try:
        _k, proc = _run_herdr(["kill", target], timeout=timeout)
        if proc.returncode in (0, 3, 11):
            killed = True
        else:
            _code, msg = _extract_error_message(proc)
            errors.append(f"kill: {msg}")
    except HerdrError as exc:
        errors.append(f"kill: {exc}")

    if remove:
        try:
            _k, proc_rm = _run_herdr(["rm", target], timeout=timeout)
            if proc_rm.returncode in (0, 3):
                removed = True
            else:
                _code, msg = _extract_error_message(proc_rm)
                errors.append(f"rm: {msg}")
        except HerdrError as exc:
            errors.append(f"rm: {exc}")

    invalidate_agents_cache()
    if errors and not best_effort:
        raise HerdrError("; ".join(errors), code="hc_cleanup_error", status_code=502)
    return {"ok": not errors, "address": target, "killed": killed, "removed": removed, "errors": errors}
