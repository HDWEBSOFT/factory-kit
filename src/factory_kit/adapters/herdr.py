"""Herdr integration adapter supporting both herdr-core (`hc` + `herdr-app`) and legacy `herdr`."""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from factory_kit.config import get_herdr_config, utc_now_iso

SAFE_KEY_ALLOWLIST: frozenset[str] = frozenset(
    {
        "y",
        "n",
        "enter",
        "esc",
        "escape",
        "tab",
        "space",
        "up",
        "down",
        "left",
        "right",
        "ctrl+c",
        "1",
        "2",
        "3",
        "4",
        "5",
        "6",
        "7",
        "8",
        "9",
    }
)

TERMINAL_STAGES: frozenset[str] = frozenset({"merged", "failed"})
SHELL_AGENTS: frozenset[str] = frozenset({"", "sh", "bash", "zsh", "fish", "nu", "pwsh", "cmd"})

_AGENTS_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_AGENTS_CACHE_TTL_S = 2.0


class HerdrError(RuntimeError):
    """Raised when a Herdr bridge command fails."""

    def __init__(self, message: str, code: str = "herdr_error", status_code: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _find_executable(name_or_path: str) -> str | None:
    if not name_or_path:
        return None
    try:
        found = shutil.which(name_or_path)
        if found:
            return found
    except OSError:
        pass
    for candidate in (Path(name_or_path).expanduser(), Path.home() / ".local" / "bin" / name_or_path):
        try:
            if candidate.is_absolute() and candidate.exists() and os.access(candidate, os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return None


def _backend_kind_for_binary(binary_path: str) -> str:
    stem = Path(binary_path).name.lower()
    if stem in ("hc", "herdr-core"):
        return "hc"
    return "legacy"


def resolve_herdr_backend() -> tuple[str, str] | None:
    """Resolve active Herdr CLI backend: ('hc', path) or ('legacy', path) or None."""
    cfg = get_herdr_config()
    if not cfg.get("enabled", True):
        return None
    configured = str(cfg.get("binary") or "auto").strip()
    if not configured or configured.lower() == "auto":
        for name, kind in (("hc", "hc"), ("herdr-core", "hc"), ("herdr", "legacy")):
            found = _find_executable(name)
            if found:
                return kind, found
        return None
    found = _find_executable(configured)
    if found:
        return _backend_kind_for_binary(found), found
    # Graceful fallback if config still points to legacy `herdr` after upgrading to `hc`
    if configured.lower() == "herdr":
        for name in ("hc", "herdr-core"):
            alt = _find_executable(name)
            if alt:
                return "hc", alt
    return None


def resolve_herdr_binary() -> str | None:
    backend = resolve_herdr_backend()
    return backend[1] if backend else None


def resolve_herdr_app_binary() -> str | None:
    return _find_executable("herdr-app")


def is_in_herdr_pane() -> bool:
    if os.environ.get("HC_TERMINAL_ID"):
        return True
    return os.environ.get("HERDR_ENV") == "1" and bool(os.environ.get("HERDR_PANE_ID"))


def current_herdr_context() -> dict[str, Any] | None:
    hc_tid = os.environ.get("HC_TERMINAL_ID", "").strip()
    if hc_tid:
        return {
            "kind": "herdr-core",
            "session": "",
            "workspace_id": "",
            "tab_id": "",
            "pane_id": hc_tid,
            "updated_at": utc_now_iso(),
        }
    if os.environ.get("HERDR_ENV") == "1" and os.environ.get("HERDR_PANE_ID"):
        return {
            "kind": "herdr",
            "session": os.environ.get("HERDR_SESSION", ""),
            "workspace_id": os.environ.get("HERDR_WORKSPACE_ID", ""),
            "tab_id": os.environ.get("HERDR_TAB_ID", ""),
            "pane_id": os.environ.get("HERDR_PANE_ID", ""),
            "updated_at": utc_now_iso(),
        }
    return None


def _run_cmd(
    cmd: list[str],
    *,
    timeout: float = 4.0,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HerdrError(f"Herdr command timed out after {timeout}s", code="herdr_timeout", status_code=504) from exc
    except OSError as exc:
        raise HerdrError(f"Failed to execute {cmd[0]}: {exc}", code="herdr_unavailable", status_code=503) from exc


def _run_herdr(
    args: list[str],
    *,
    timeout: float = 4.0,
    session_override: str | None = None,
    stdin_text: str | None = None,
) -> tuple[str, subprocess.CompletedProcess[str]]:
    backend = resolve_herdr_backend()
    if not backend:
        raise HerdrError("Herdr binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    kind, binary = backend
    cmd = [binary]
    if kind == "legacy":
        cfg = get_herdr_config()
        session = session_override if session_override is not None else str(cfg.get("session") or "").strip()
        if session:
            cmd.extend(["--session", session])
    cmd.extend(args)
    return kind, _run_cmd(cmd, timeout=timeout, stdin_text=stdin_text)


def _parse_json_output(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _extract_error_message(proc: subprocess.CompletedProcess[str]) -> tuple[str, str]:
    parsed = _parse_json_output(proc.stderr) or _parse_json_output(proc.stdout)
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "herdr_error")
            msg = str(err.get("message") or proc.stderr or proc.stdout).strip()
            return code, msg
        if isinstance(err, str):
            return err, str(parsed.get("message") or err)
    raw = (proc.stderr or proc.stdout or f"herdr exited with code {proc.returncode}").strip()
    return "herdr_error", raw


def herdr_version() -> str | None:
    binary = resolve_herdr_binary()
    if not binary:
        return None
    try:
        proc = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=3.0, check=False)
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def report_job_metadata(
    pane_id: str,
    *,
    project_slug: str,
    job_id: str,
    stage: str,
    round_num: int = 0,
    stage_label: str | None = None,
    session_override: str | None = None,
) -> bool:
    """Push display-only metadata tokens/labels into Herdr (best-effort)."""
    if not pane_id:
        return False
    backend = resolve_herdr_backend()
    if not backend:
        return False
    kind, _binary = backend
    display_stage = stage_label or stage

    if kind == "hc":
        args = [
            "label",
            pane_id,
            f"factory_project={project_slug}",
            f"factory_job={job_id}",
            f"factory_stage={display_stage}",
            f"factory_round=R{round_num}",
        ]
    else:
        cfg = get_herdr_config()
        args = [
            "pane",
            "report-metadata",
            "--source",
            "factory-kit",
            pane_id,
            "--token",
            f"factory_project={project_slug}",
            "--token",
            f"factory_job={job_id}",
            "--token",
            f"factory_stage={display_stage}",
            "--token",
            f"factory_round=R{round_num}",
            "--title",
            f"{job_id} · {display_stage}",
        ]
        ttl_ms = int(cfg.get("metadata_ttl_ms") or 0)
        if ttl_ms > 0:
            args.extend(["--ttl-ms", str(ttl_ms)])
    try:
        _k, proc = _run_herdr(args, timeout=3.0, session_override=session_override)
        return proc.returncode == 0
    except HerdrError:
        return False


def clear_job_metadata(pane_id: str, session_override: str | None = None) -> bool:
    """Clear factory-kit metadata tokens/labels from a Herdr pane (best-effort)."""
    if not pane_id:
        return False
    backend = resolve_herdr_backend()
    if not backend:
        return False
    kind, _binary = backend

    if kind == "hc":
        args = [
            "label",
            pane_id,
            "factory_project=",
            "factory_job=",
            "factory_stage=",
            "factory_round=",
        ]
    else:
        args = [
            "pane",
            "report-metadata",
            "--source",
            "factory-kit",
            pane_id,
            "--clear-token",
            "factory_project",
            "--clear-token",
            "factory_job",
            "--clear-token",
            "factory_stage",
            "--clear-token",
            "factory_round",
            "--clear-title",
        ]
    try:
        _k, proc = _run_herdr(args, timeout=3.0, session_override=session_override)
        return proc.returncode == 0
    except HerdrError:
        return False


def _macos_notify(title: str, body: str, sound: str = "none") -> bool:
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return False
    script = f"display notification {json.dumps(body or title)} with title {json.dumps(title)}"
    if sound == "request":
        script += ' sound name "Ping"'
    elif sound == "done":
        script += ' sound name "Glass"'
    try:
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=3.0, check=False)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def notify(
    title: str,
    body: str = "",
    *,
    sound: str = "none",
    position: str | None = None,
    session_override: str | None = None,
) -> bool:
    """Show a Herdr or macOS desktop notification (best-effort)."""
    cfg = get_herdr_config()
    if not cfg.get("enabled", True):
        return False
    backend = resolve_herdr_backend()
    if not backend:
        return False
    kind, _binary = backend
    if sound not in ("none", "done", "request"):
        sound = "none"

    if kind == "hc":
        return _macos_notify(title, body, sound=sound)

    pos = position or str(cfg.get("notify_position") or "bottom-right")
    if pos not in ("top-left", "top-right", "bottom-left", "bottom-right"):
        pos = "bottom-right"
    args = ["notification", "show", title, "--position", pos, "--sound", sound]
    if body:
        args.extend(["--body", body])
    try:
        _k, proc = _run_herdr(args, timeout=3.0, session_override=session_override)
        return proc.returncode == 0
    except HerdrError:
        return False


def notify_stage_transition(
    project_slug: str,
    job_id: str,
    old_stage: str | None,
    new_stage: str,
    *,
    title: str = "",
    note: str = "",
    pr_url: str | None = None,
) -> bool:
    """Notify only when entering a configured notification stage."""
    if old_stage == new_stage:
        return False
    cfg = get_herdr_config()
    notify_stages = set(cfg.get("notify_stages") or [])
    if new_stage not in notify_stages:
        return False

    if new_stage == "needs-human":
        toast_title = f"Factory: needs human ({project_slug})"
        toast_body = f"{job_id} · {note or title or 'Action required'}"
        sound = "request"
    elif new_stage == "failed":
        toast_title = f"Factory: failed ({project_slug})"
        toast_body = f"{job_id} · {note or title or 'Job failed'}"
        sound = "request"
    elif new_stage == "pr-open":
        toast_title = f"Factory: PR ready ({project_slug})"
        toast_body = f"{job_id} · {pr_url or title or 'Pull request opened'}"
        sound = "done"
    else:
        toast_title = f"Factory: {new_stage} ({project_slug})"
        toast_body = f"{job_id} · {title}"
        sound = "done" if new_stage == "merged" else "none"
    return notify(toast_title, toast_body, sound=sound)


def herdr_sidebar_snippet() -> str:
    backend = resolve_herdr_backend()
    if backend and backend[0] == "hc":
        return (
            "# Detected herdr-core (hc) + Herdr.app.\n"
            "# Factory Kit automatically sets terminal labels via `hc label <id> factory_job=... factory_stage=...`.\n"
            "# No manual ~/.config/herdr/config.toml edit is required.\n"
        )
    return (
        "# Add to ~/.config/herdr/config.toml (legacy herdr 0.9.x) to display Factory Kit tokens in the sidebar:\n"
        "[ui.sidebar.agents]\n"
        'rows = [\n'
        '  ["state_icon", "workspace", "tab"],\n'
        '  ["agent", { token = "$factory_job", fg = "#89b4fa", bold = true }, '
        '{ token = "$factory_stage", fg = "#f9e2af" }],\n'
        "]\n"
    )


def _normalize_legacy_agent_info(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "pane_id": str(raw.get("pane_id") or ""),
        "workspace_id": str(raw.get("workspace_id") or ""),
        "tab_id": str(raw.get("tab_id") or ""),
        "terminal_id": raw.get("terminal_id"),
        "agent": str(raw.get("agent") or ""),
        "display_agent": raw.get("display_agent") or raw.get("agent"),
        "name": raw.get("name"),
        "status": str(raw.get("agent_status") or raw.get("status") or "unknown"),
        "cwd": raw.get("cwd") or "",
        "foreground_cwd": raw.get("foreground_cwd") or "",
        "focused": bool(raw.get("focused", False)),
        "interactive_ready": raw.get("interactive_ready"),
        "title": raw.get("title") or raw.get("terminal_title_stripped") or raw.get("terminal_title") or "",
        "tokens": raw.get("tokens") if isinstance(raw.get("tokens"), dict) else {},
    }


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


def list_agents(*, use_cache: bool = True, session_override: str | None = None) -> list[dict[str, Any]]:
    global _AGENTS_CACHE
    now = time.monotonic()
    if use_cache and session_override is None and _AGENTS_CACHE is not None:
        ts, cached = _AGENTS_CACHE
        if now - ts < _AGENTS_CACHE_TTL_S:
            return list(cached)

    backend = resolve_herdr_backend()
    if not backend:
        raise HerdrError("Herdr binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    kind, _binary = backend

    if kind == "hc":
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
    else:
        _k, proc = _run_herdr(["agent", "list"], timeout=4.0, session_override=session_override)
        if proc.returncode != 0:
            code, msg = _extract_error_message(proc)
            raise HerdrError(msg, code=code, status_code=503)
        parsed = _parse_json_output(proc.stdout)
        raw_agents: list[Any] = []
        if isinstance(parsed, list):
            raw_agents = parsed
        elif isinstance(parsed, dict):
            result = parsed.get("result", parsed)
            if isinstance(result, list):
                raw_agents = result
            elif isinstance(result, dict):
                candidates = result.get("agents")
                if isinstance(candidates, list):
                    raw_agents = candidates
        agents = [
            _normalize_legacy_agent_info(item)
            for item in raw_agents
            if isinstance(item, dict) and item.get("pane_id")
        ]

    if session_override is None:
        _AGENTS_CACHE = (now, agents)
    return list(agents)


def invalidate_agents_cache() -> None:
    global _AGENTS_CACHE
    _AGENTS_CACHE = None


def get_snapshot(session_override: str | None = None) -> dict[str, Any]:
    backend = resolve_herdr_backend()
    if not backend:
        raise HerdrError("Herdr binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    kind, _binary = backend
    args = ["ls", "--json"] if kind == "hc" else ["api", "snapshot"]
    _k, proc = _run_herdr(args, timeout=4.0, session_override=session_override)
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        raise HerdrError(msg, code=code, status_code=503)
    parsed = _parse_json_output(proc.stdout)
    if not isinstance(parsed, dict):
        return {}
    result = parsed.get("result", parsed)
    return result if isinstance(result, dict) else {}


def herdr_status(session_override: str | None = None) -> dict[str, Any]:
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
    backend = resolve_herdr_backend()
    if not backend:
        return {
            "enabled": True,
            "backend": None,
            "available": False,
            "binary": None,
            "version": None,
            "error": "herdr/hc binary not found",
            "agents": [],
        }
    kind, binary = backend
    ver = herdr_version()
    try:
        agents = list_agents(use_cache=True, session_override=session_override)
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
    """Resolve a job's Herdr pane/terminal binding: 'bound', 'inferred', or 'unbound'."""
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


def read_agent_output(
    target: str,
    *,
    lines: int = 150,
    source: str = "recent",
    fmt: str = "text",
    session_override: str | None = None,
) -> dict[str, Any]:
    backend = resolve_herdr_backend()
    if not backend:
        raise HerdrError("Herdr binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    kind, _binary = backend
    clamped_lines = max(10, min(lines, 1000))

    if kind == "hc":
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

    if source not in ("visible", "recent", "recent-unwrapped", "detection"):
        source = "recent"
    if fmt not in ("text", "ansi"):
        fmt = "text"
    _k, proc = _run_herdr(
        ["agent", "read", target, "--source", source, "--lines", str(clamped_lines), "--format", fmt],
        timeout=4.0,
        session_override=session_override,
    )
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)

    parsed = _parse_json_output(proc.stdout)
    if isinstance(parsed, dict):
        result = parsed.get("result", parsed)
        if isinstance(result, dict):
            inner = result.get("read") if isinstance(result.get("read"), dict) else result
            return {
                "pane_id": str(inner.get("pane_id") or target),
                "text": str(inner.get("text") or ""),
                "truncated": bool(inner.get("truncated", False)),
                "revision": inner.get("revision"),
                "source": str(inner.get("source") or source),
            }
    return {
        "pane_id": target,
        "text": proc.stdout,
        "truncated": False,
        "revision": None,
        "source": source,
    }


def send_prompt(
    target: str,
    text: str,
    *,
    force: bool = False,
    session_override: str | None = None,
) -> dict[str, Any]:
    clean_text = text.strip()
    if not clean_text:
        raise HerdrError("Prompt text cannot be empty", code="empty_prompt", status_code=400)

    agents = list_agents(use_cache=False, session_override=session_override)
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

    backend = resolve_herdr_backend()
    if not backend:
        raise HerdrError("Herdr binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    kind, _binary = backend

    if kind == "hc":
        args = ["send", "--json"]
        if force:
            args.append("--force")
        args.extend([target, clean_text])
        _k, proc = _run_herdr(args, timeout=6.0)
    else:
        _k, proc = _run_herdr(["agent", "prompt", target, clean_text], timeout=6.0, session_override=session_override)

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


def send_keys(
    target: str,
    keys: list[str],
    *,
    session_override: str | None = None,
) -> dict[str, Any]:
    clean_keys = validate_keys(keys)
    backend = resolve_herdr_backend()
    if not backend:
        raise HerdrError("Herdr binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    kind, _binary = backend
    args = ["keys", "--json", target, *clean_keys] if kind == "hc" else ["agent", "send-keys", target, *clean_keys]
    _k, proc = _run_herdr(args, timeout=5.0, session_override=session_override)
    invalidate_agents_cache()
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)
    return {"ok": True, "pane_id": target, "keys": clean_keys}


def focus_agent(target: str, *, session_override: str | None = None) -> dict[str, Any]:
    backend = resolve_herdr_backend()
    if not backend:
        raise HerdrError("Herdr binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    kind, _binary = backend

    if kind == "hc":
        herdr_app = resolve_herdr_app_binary()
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

    _k, proc = _run_herdr(["agent", "focus", target], timeout=4.0, session_override=session_override)
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)
    return {"ok": True, "pane_id": target}


def _require_hc_backend() -> str:
    backend = resolve_herdr_backend()
    if not backend:
        raise HerdrError("Herdr binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    kind, binary = backend
    if kind != "hc":
        raise HerdrError(
            "Worker dispatch requires herdr-core (`hc`); legacy `herdr` 0.9.x does not support `hc run --bg`.",
            code="hc_required",
            status_code=501,
        )
    return binary


def set_terminal_labels(target: str, labels: dict[str, str], *, timeout: float = 3.0) -> bool:
    """Attach key=value labels to an `hc` terminal (best-effort)."""
    if not target or not labels:
        return False
    backend = resolve_herdr_backend()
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


TERMINAL_NAME_MAX: int = 32  # hc accepts 1-32 characters of a-z 0-9 - _ .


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
        info = get_terminal(lookup_target, timeout=5.0)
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
        set_terminal_labels(addr, labels)
    if show_tab:
        herdr_app = resolve_herdr_app_binary()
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


# ---------------------------------------------------------------------------
# Phase 1.5: Remote machine transport helpers (`hc machine`, `hc exec`, `hc file`)
# ---------------------------------------------------------------------------


def list_machines(*, timeout: float = 5.0) -> list[dict[str, Any]]:
    """Return configured remote machines from `hc machine ls`."""
    _require_hc_backend()
    _k, proc = _run_herdr(["machine", "ls"], timeout=timeout)
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        raise HerdrError(msg, code=code, status_code=502)
    parsed = _parse_json_output(proc.stdout)
    raw_items: list[Any] = []
    if isinstance(parsed, list):
        raw_items = parsed
    elif isinstance(parsed, dict):
        for key in ("machines", "items", "result"):
            cand = parsed.get(key)
            if isinstance(cand, list):
                raw_items = cand
                break
    out: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("id") or "").strip()
        if not name:
            continue
        status = str(item.get("status") or item.get("state") or "unknown").strip().lower()
        online = status in ("connected", "online", "ready", "ok", "live", "up") or bool(item.get("connected", False))
        if status in ("needs_login", "disconnected", "offline", "error", "failed", "down"):
            online = False
        out.append(
            {
                "name": name,
                "status": status,
                "online": online,
                "keeps_running_after_logout": item.get("keeps_running_after_logout"),
                "raw": item,
            }
        )
    return out


def get_machine_status(machine: str, *, timeout: float = 5.0) -> dict[str, Any]:
    """Check whether a named remote machine is configured in `hc` and currently online."""
    machines = list_machines(timeout=timeout)
    for item in machines:
        if item["name"] == machine:
            return {
                "name": machine,
                "configured": True,
                "online": bool(item["online"]),
                "status": item["status"],
                "raw": item["raw"],
            }
    return {
        "name": machine,
        "configured": False,
        "online": False,
        "status": "not_configured",
        "raw": None,
    }


def exec_remote(
    machine: str,
    cmd: list[str] | str,
    *,
    cwd: str | None = None,
    stdin_text: str | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Run a short bounded command on a remote machine via `hc exec --on <machine>`."""
    _require_hc_backend()
    clamped_timeout = max(5, min(600, int(timeout)))
    args = ["exec", "--on", machine, "--timeout", str(clamped_timeout)]
    if cwd:
        args.extend(["--cwd", str(cwd)])
    if stdin_text is not None:
        args.append("-i")
    args.append("--")
    if isinstance(cmd, str):
        args.extend(["sh", "-c", cmd])
    else:
        args.extend([str(part) for part in cmd])

    _k, proc = _run_herdr(args, timeout=float(clamped_timeout) + 15.0, stdin_text=stdin_text)
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def write_remote_file(machine: str, remote_path: str, content: str, *, timeout: float = 20.0) -> None:
    """Write a UTF-8 text file on a remote machine via `hc file write --on <machine>`."""
    _require_hc_backend()
    _k, proc = _run_herdr(
        ["file", "write", "--on", machine, str(remote_path)],
        timeout=timeout,
        stdin_text=content,
    )
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        raise HerdrError(f"hc file write failed for {machine}:{remote_path}: {msg}", code=code, status_code=502)


def read_remote_file(machine: str, remote_path: str, *, timeout: float = 20.0) -> str:
    """Read a UTF-8 text file from a remote machine via `hc file read --on <machine>`."""
    _require_hc_backend()
    _k, proc = _run_herdr(
        ["file", "read", "--on", machine, str(remote_path)],
        timeout=timeout,
    )
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if proc.returncode == 3 or "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(f"hc file read failed for {machine}:{remote_path}: {msg}", code=code, status_code=status)
    return proc.stdout


REMOTE_CHUNK_BYTES: int = 2 * 1024 * 1024  # 2 MiB raw (~2.67 MiB base64, safely under hc's 8 MB RPC cap)


def write_remote_bytes(
    machine: str,
    remote_path: str,
    data: bytes,
    *,
    timeout: float = 60.0,
    chunk_size: int = REMOTE_CHUNK_BYTES,
) -> None:
    """Binary-safe, chunked remote file write over `hc exec -i` using base64 + Python 3.

    Payloads larger than `chunk_size` are streamed in chunks to a temporary sibling file
    and atomically moved into place so large git bundles never hit `hc`'s 8 MB RPC limit.
    """
    eff_chunk = max(64 * 1024, int(chunk_size))
    if len(data) <= eff_chunk:
        b64 = base64.b64encode(data).decode("ascii")
        py_script = (
            "import base64, pathlib, sys; "
            "p = pathlib.Path(sys.argv[1]); "
            "p.parent.mkdir(parents=True, exist_ok=True); "
            "p.write_bytes(base64.b64decode(sys.stdin.read()))"
        )
        res = exec_remote(
            machine,
            ["python3", "-c", py_script, str(remote_path)],
            stdin_text=b64,
            timeout=timeout,
        )
        if not res["ok"]:
            raise HerdrError(
                f"Remote binary write failed for {machine}:{remote_path}: {res['stderr'].strip() or res['stdout'].strip()}",
                code="remote_write_failed",
                status_code=502,
            )
        return

    tmp_path = f"{remote_path}.fkpart-{secrets.token_hex(4)}"
    py_chunk = (
        "import base64, pathlib, sys\n"
        "p = pathlib.Path(sys.argv[1])\n"
        "mode = sys.argv[2]\n"
        "p.parent.mkdir(parents=True, exist_ok=True)\n"
        "chunk = base64.b64decode(sys.stdin.read())\n"
        "with p.open(mode) as fh:\n"
        "    fh.write(chunk)\n"
    )
    try:
        for offset in range(0, len(data), eff_chunk):
            part = data[offset : offset + eff_chunk]
            mode = "wb" if offset == 0 else "ab"
            b64 = base64.b64encode(part).decode("ascii")
            res = exec_remote(
                machine,
                ["python3", "-c", py_chunk, tmp_path, mode],
                stdin_text=b64,
                timeout=timeout,
            )
            if not res["ok"]:
                raise HerdrError(
                    f"Remote chunked write failed for {machine}:{remote_path} at offset {offset}: "
                    f"{res['stderr'].strip() or res['stdout'].strip()}",
                    code="remote_write_failed",
                    status_code=502,
                )
        mv_res = exec_remote(
            machine,
            ["python3", "-c", "import os, sys; os.replace(sys.argv[1], sys.argv[2])", tmp_path, str(remote_path)],
            timeout=20.0,
        )
        if not mv_res["ok"]:
            raise HerdrError(
                f"Remote finalize rename failed for {machine}:{remote_path}: "
                f"{mv_res['stderr'].strip() or mv_res['stdout'].strip()}",
                code="remote_write_failed",
                status_code=502,
            )
    except Exception:
        try:
            exec_remote(machine, ["rm", "-f", tmp_path], timeout=10.0)
        except HerdrError:
            pass
        raise


def read_remote_bytes(
    machine: str,
    remote_path: str,
    *,
    timeout: float = 60.0,
    chunk_size: int = REMOTE_CHUNK_BYTES,
) -> bytes:
    """Binary-safe, chunked remote file read over `hc exec` using base64 + Python 3."""
    eff_chunk = max(64 * 1024, int(chunk_size))
    size_res = exec_remote(
        machine,
        ["python3", "-c", "import pathlib, sys; print(pathlib.Path(sys.argv[1]).stat().st_size)", str(remote_path)],
        timeout=15.0,
    )
    if not size_res["ok"]:
        raise HerdrError(
            f"Remote binary stat failed for {machine}:{remote_path}: {size_res['stderr'].strip() or size_res['stdout'].strip()}",
            code="remote_read_failed",
            status_code=502,
        )
    try:
        total_size = int((size_res["stdout"] or "0").strip())
    except ValueError as exc:
        raise HerdrError(
            f"Invalid remote file size for {machine}:{remote_path}: {size_res['stdout']!r}",
            code="remote_read_failed",
            status_code=502,
        ) from exc

    if total_size == 0:
        return b""

    py_slice = (
        "import base64, sys\n"
        "p, off, ln = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])\n"
        "with open(p, 'rb') as fh:\n"
        "    fh.seek(off)\n"
        "    data = fh.read(ln)\n"
        "sys.stdout.write(base64.b64encode(data).decode('ascii'))\n"
    )
    out = bytearray()
    for offset in range(0, total_size, eff_chunk):
        length = min(eff_chunk, total_size - offset)
        res = exec_remote(
            machine,
            ["python3", "-c", py_slice, str(remote_path), str(offset), str(length)],
            timeout=timeout,
        )
        if not res["ok"]:
            raise HerdrError(
                f"Remote binary read failed for {machine}:{remote_path} at offset {offset}: "
                f"{res['stderr'].strip() or res['stdout'].strip()}",
                code="remote_read_failed",
                status_code=502,
            )
        try:
            out.extend(base64.b64decode(res["stdout"].strip()))
        except Exception as exc:
            raise HerdrError(
                f"Invalid base64 payload from {machine}:{remote_path} at offset {offset}: {exc}",
                code="remote_decode_failed",
            ) from exc
    return bytes(out)


def remote_path_exists(machine: str, remote_path: str, *, timeout: float = 10.0) -> bool:
    """Check whether a file exists on a remote machine."""
    res = exec_remote(machine, ["test", "-e", str(remote_path)], timeout=timeout)
    return bool(res["ok"])
