"""herdr-core (`hc` + `herdr-app`) interactive agent discovery, output reading, prompt, keys, and focus controls."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr.core import (
    SAFE_KEY_ALLOWLIST,
    SHELL_AGENTS,
    HerdrError,
    _extract_error_message,
    _parse_json_output,
    _pkg_attr,
    _run_cmd,
    _run_herdr,
    herdr_version,
    resolve_herdr_app_binary,
    resolve_herdr_backend,
)
from factory_kit.config import get_herdr_config

_AGENTS_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_AGENTS_CACHE_TTL_S = 2.0


def _normalize_hc_terminal(raw: dict[str, Any]) -> dict[str, Any]:
    addr = str(raw.get("address") or raw.get("id") or "")
    where = str(raw.get("where") or "")
    agent_kind = str(raw.get("agent") or "")
    status = str(raw.get("status") or "idle")
    cwd = str(raw.get("cwd") or "")
    return {
        "pane_id": addr,
        "workspace_id": where,
        "tab_id": "",
        "terminal_id": addr,
        "agent": agent_kind,
        "display_agent": raw.get("name") or agent_kind,
        "name": raw.get("name"),
        "status": status,
        "cwd": cwd,
        "foreground_cwd": cwd,
        "focused": bool(raw.get("focused", False)),
        "interactive_ready": status in ("idle", "done"),
        "title": where,
        "tokens": raw.get("labels") if isinstance(raw.get("labels"), dict) else {},
    }


def _is_hc_agent_terminal(raw: dict[str, Any]) -> bool:
    if str(raw.get("state") or "live").lower() != "live":
        return False
    if raw.get("status"):
        return True
    agent_kind = str(raw.get("agent") or "").strip().lower()
    return agent_kind not in SHELL_AGENTS


def list_agents(*, use_cache: bool = True) -> list[dict[str, Any]]:
    global _AGENTS_CACHE
    now = time.monotonic()
    if use_cache and _AGENTS_CACHE is not None:
        ts, cached = _AGENTS_CACHE
        if now - ts < _AGENTS_CACHE_TTL_S:
            return list(cached)

    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
    if not backend:
        raise HerdrError("herdr-core (`hc`) binary not found or disabled in config", code="herdr_unavailable", status_code=503)

    _k, proc = _run_herdr(["ls", "--json"], timeout=4.0)
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        raise HerdrError(msg, code=code, status_code=503)
    parsed = _parse_json_output(proc.stdout)
    terminals = parsed.get("terminals") if isinstance(parsed, dict) else parsed
    if not isinstance(terminals, list):
        terminals = []
    agents = [
        _normalize_hc_terminal(item)
        for item in terminals
        if isinstance(item, dict) and item.get("address") and _is_hc_agent_terminal(item)
    ]

    _AGENTS_CACHE = (now, agents)
    return list(agents)


def invalidate_agents_cache() -> None:
    global _AGENTS_CACHE
    _AGENTS_CACHE = None


def get_snapshot() -> dict[str, Any]:
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
    if not backend:
        raise HerdrError("herdr-core (`hc`) binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    _k, proc = _run_herdr(["ls", "--json"], timeout=4.0)
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        raise HerdrError(msg, code=code, status_code=503)
    parsed = _parse_json_output(proc.stdout)
    if not isinstance(parsed, dict):
        return {}
    result = parsed.get("result", parsed)
    return result if isinstance(result, dict) else {}


def herdr_status() -> dict[str, Any]:
    cfg = get_herdr_config()
    enabled = bool(cfg.get("enabled", True))
    if not enabled:
        return {
            "enabled": False,
            "backend": None,
            "available": False,
            "binary": None,
            "version": None,
            "error": "Herdr integration is disabled in config.toml",
            "agents": [],
        }
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
    if not backend:
        return {
            "enabled": True,
            "backend": None,
            "available": False,
            "binary": None,
            "version": None,
            "error": "herdr-core (`hc`) binary not found",
            "agents": [],
        }
    kind, binary = backend
    ver = _pkg_attr("herdr_version", herdr_version)()
    try:
        agents = _pkg_attr("list_agents", list_agents)(use_cache=True)
        return {
            "enabled": True,
            "backend": kind,
            "available": True,
            "binary": binary,
            "version": ver,
            "error": None,
            "agents": agents,
        }
    except HerdrError as exc:
        return {
            "enabled": True,
            "backend": kind,
            "available": False,
            "binary": binary,
            "version": ver,
            "error": str(exc),
            "agents": [],
        }


def _norm_path(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return raw.rstrip("/")


def resolve_agent_for_job(
    *,
    runtime: dict[str, Any] | None,
    project_root: Path,
    worktree: str,
    agents: list[dict[str, Any]],
) -> dict[str, Any]:
    """Resolve a job's Herdr terminal binding: 'bound', 'inferred', or 'unbound'."""
    bound_pane = str((runtime or {}).get("pane_id") or "").strip()
    if bound_pane:
        for ag in agents:
            if ag["pane_id"] == bound_pane:
                return {
                    "binding_mode": "bound",
                    "bound_pane_id": bound_pane,
                    "agent": ag,
                    "stale_binding": False,
                }
        return {
            "binding_mode": "unbound",
            "bound_pane_id": bound_pane,
            "agent": None,
            "stale_binding": True,
        }

    wt_path = _norm_path(str((project_root / worktree).resolve())) if worktree else ""
    root_norm = _norm_path(str(project_root))

    for target_cwd in (wt_path, root_norm):
        if not target_cwd:
            continue
        for ag in agents:
            ag_cwd = _norm_path(ag.get("foreground_cwd") or ag.get("cwd"))
            if ag_cwd and (ag_cwd == target_cwd or ag_cwd.startswith(target_cwd + "/")):
                return {
                    "binding_mode": "inferred",
                    "bound_pane_id": None,
                    "agent": ag,
                    "stale_binding": False,
                }

    return {
        "binding_mode": "unbound",
        "bound_pane_id": None,
        "agent": None,
        "stale_binding": False,
    }


def read_agent_output(target: str, *, lines: int = 150) -> dict[str, Any]:
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
    if not backend:
        raise HerdrError("herdr-core (`hc`) binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    clamped_lines = max(10, min(lines, 1000))

    _k, proc = _run_herdr(["read", target, "--lines", str(clamped_lines)], timeout=4.0)
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)
    return {
        "pane_id": target,
        "text": proc.stdout,
        "truncated": False,
        "revision": None,
        "source": "hc-read",
    }


def send_prompt(target: str, text: str, *, force: bool = False) -> dict[str, Any]:
    clean_text = text.strip()
    if not clean_text:
        raise HerdrError("Prompt text cannot be empty", code="empty_prompt", status_code=400)

    agents = _pkg_attr("list_agents", list_agents)(use_cache=False)
    matched = next((a for a in agents if a["pane_id"] == target or a.get("name") == target), None)
    if matched is None:
        raise HerdrError(f"Agent '{target}' is not currently running in Herdr", code="agent_not_found", status_code=404)
    if matched["status"] == "blocked":
        raise HerdrError(
            "Agent is currently blocked waiting for terminal approval; use send-keys or Focus in Herdr first.",
            code="agent_blocked",
            status_code=409,
        )
    if matched["status"] == "working" and not force:
        raise HerdrError(
            "Agent is currently working; pass force=true to submit prompt anyway.",
            code="agent_working",
            status_code=409,
        )

    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
    if not backend:
        raise HerdrError("herdr-core (`hc`) binary not found or disabled in config", code="herdr_unavailable", status_code=503)

    args = ["send", "--json"]
    if force:
        args.append("--force")
    args.extend([target, clean_text])
    _k, proc = _run_herdr(args, timeout=6.0)

    invalidate_agents_cache()
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 409 if "blocked" in code or "blocked" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)
    return {"ok": True, "pane_id": matched["pane_id"], "status_before": matched["status"]}


def validate_keys(keys: list[str]) -> list[str]:
    if not keys:
        raise HerdrError("At least one key must be specified", code="empty_keys", status_code=400)
    if len(keys) > 8:
        raise HerdrError("Too many keys in a single request (max 8)", code="too_many_keys", status_code=400)
    normalized: list[str] = []
    for raw in keys:
        k = str(raw).strip().lower()
        if k == "escape":
            k = "esc"
        if k not in SAFE_KEY_ALLOWLIST:
            raise HerdrError(f"Key '{raw}' is not allowed", code="disallowed_key", status_code=400)
        normalized.append(k)
    return normalized


def send_keys(target: str, keys: list[str]) -> dict[str, Any]:
    clean_keys = validate_keys(keys)
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
    if not backend:
        raise HerdrError("herdr-core (`hc`) binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    _k, proc = _run_herdr(["keys", "--json", target, *clean_keys], timeout=5.0)
    invalidate_agents_cache()
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)
    return {"ok": True, "pane_id": target, "keys": clean_keys}


def focus_agent(target: str) -> dict[str, Any]:
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
    if not backend:
        raise HerdrError("herdr-core (`hc`) binary not found or disabled in config", code="herdr_unavailable", status_code=503)

    herdr_app = _pkg_attr("resolve_herdr_app_binary", resolve_herdr_app_binary)()
    if not herdr_app:
        raise HerdrError("herdr-app CLI not found; cannot focus terminal window", code="herdr_app_missing", status_code=503)
    proc = _run_cmd([herdr_app, "do", "agent.focus", "--terminal", target], timeout=4.0)
    if proc.returncode != 0:
        # Fallback to pane.focus for non-agent terminals
        proc = _run_cmd([herdr_app, "do", "pane.focus", "--terminal", target], timeout=4.0)
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)
    if sys.platform == "darwin":
        subprocess.run(["open", "-a", "Herdr"], capture_output=True, check=False)
    return {"ok": True, "pane_id": target}
