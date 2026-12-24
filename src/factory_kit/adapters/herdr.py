"""Herdr CLI integration adapter (Phase 1 sidebar/notifications + Phase 2 interactive agent bridge)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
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

_AGENTS_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_AGENTS_CACHE_TTL_S = 2.0


class HerdrError(RuntimeError):
    """Raised when a Herdr bridge command fails."""

    def __init__(self, message: str, code: str = "herdr_error", status_code: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def resolve_herdr_binary() -> str | None:
    cfg = get_herdr_config()
    if not cfg.get("enabled", True):
        return None
    configured = str(cfg.get("binary") or "herdr").strip()
    if not configured:
        return None
    found = shutil.which(configured)
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / "herdr"
    if local_bin.exists() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return None


def is_in_herdr_pane() -> bool:
    return os.environ.get("HERDR_ENV") == "1" and bool(os.environ.get("HERDR_PANE_ID"))


def current_herdr_context() -> dict[str, Any] | None:
    if not is_in_herdr_pane():
        return None
    return {
        "kind": "herdr",
        "session": os.environ.get("HERDR_SESSION", ""),
        "workspace_id": os.environ.get("HERDR_WORKSPACE_ID", ""),
        "tab_id": os.environ.get("HERDR_TAB_ID", ""),
        "pane_id": os.environ.get("HERDR_PANE_ID", ""),
        "updated_at": utc_now_iso(),
    }


def _build_base_cmd(session_override: str | None = None) -> list[str] | None:
    binary = resolve_herdr_binary()
    if not binary:
        return None
    cfg = get_herdr_config()
    session = session_override if session_override is not None else str(cfg.get("session") or "").strip()
    cmd = [binary]
    if session:
        cmd.extend(["--session", session])
    return cmd


def _run_herdr(
    args: list[str],
    *,
    timeout: float = 4.0,
    session_override: str | None = None,
) -> subprocess.CompletedProcess[str]:
    base = _build_base_cmd(session_override=session_override)
    if not base:
        raise HerdrError("Herdr binary not found or disabled in config", code="herdr_unavailable", status_code=503)
    try:
        return subprocess.run(
            [*base, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HerdrError(f"Herdr command timed out after {timeout}s", code="herdr_timeout", status_code=504) from exc
    except OSError as exc:
        raise HerdrError(f"Failed to execute herdr: {exc}", code="herdr_unavailable", status_code=503) from exc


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
    """Push display-only metadata tokens into Herdr's sidebar (best-effort)."""
    if not pane_id:
        return False
    cfg = get_herdr_config()
    if not cfg.get("enabled", True):
        return False
    display_stage = stage_label or stage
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
        proc = _run_herdr(args, timeout=3.0, session_override=session_override)
        return proc.returncode == 0
    except HerdrError:
        return False


def clear_job_metadata(pane_id: str, session_override: str | None = None) -> bool:
    """Clear factory-kit metadata tokens from a Herdr pane (best-effort)."""
    if not pane_id:
        return False
    cfg = get_herdr_config()
    if not cfg.get("enabled", True):
        return False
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
        proc = _run_herdr(args, timeout=3.0, session_override=session_override)
        return proc.returncode == 0
    except HerdrError:
        return False


def notify(
    title: str,
    body: str = "",
    *,
    sound: str = "none",
    position: str | None = None,
    session_override: str | None = None,
) -> bool:
    """Show a Herdr in-app/system toast notification (best-effort)."""
    cfg = get_herdr_config()
    if not cfg.get("enabled", True):
        return False
    pos = position or str(cfg.get("notify_position") or "bottom-right")
    if pos not in ("top-left", "top-right", "bottom-left", "bottom-right"):
        pos = "bottom-right"
    if sound not in ("none", "done", "request"):
        sound = "none"
    args = ["notification", "show", title, "--position", pos, "--sound", sound]
    if body:
        args.extend(["--body", body])
    try:
        proc = _run_herdr(args, timeout=3.0, session_override=session_override)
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
    """Notify Herdr only when entering a configured notification stage."""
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
    return (
        "# Add to ~/.config/herdr/config.toml to display Factory Kit job & stage in Herdr's sidebar:\n"
        "[ui.sidebar.agents]\n"
        'rows = [\n'
        '  ["state_icon", "workspace", "tab"],\n'
        '  ["agent", { token = "$factory_job", fg = "#89b4fa", bold = true }, '
        '{ token = "$factory_stage", fg = "#f9e2af" }],\n'
        "]\n"
    )


def _normalize_agent_info(raw: dict[str, Any]) -> dict[str, Any]:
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


def list_agents(*, use_cache: bool = True, session_override: str | None = None) -> list[dict[str, Any]]:
    global _AGENTS_CACHE
    now = time.monotonic()
    if use_cache and session_override is None and _AGENTS_CACHE is not None:
        ts, cached = _AGENTS_CACHE
        if now - ts < _AGENTS_CACHE_TTL_S:
            return list(cached)

    proc = _run_herdr(["agent", "list"], timeout=4.0, session_override=session_override)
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

    agents = [_normalize_agent_info(item) for item in raw_agents if isinstance(item, dict) and item.get("pane_id")]
    if session_override is None:
        _AGENTS_CACHE = (now, agents)
    return list(agents)


def invalidate_agents_cache() -> None:
    global _AGENTS_CACHE
    _AGENTS_CACHE = None


def get_snapshot(session_override: str | None = None) -> dict[str, Any]:
    proc = _run_herdr(["api", "snapshot"], timeout=4.0, session_override=session_override)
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
            "available": False,
            "binary": None,
            "version": None,
            "error": "Herdr integration is disabled in config.toml",
            "agents": [],
        }
    binary = resolve_herdr_binary()
    ver = herdr_version()
    if not binary:
        return {
            "enabled": True,
            "available": False,
            "binary": None,
            "version": None,
            "error": "herdr binary not found",
            "agents": [],
        }
    try:
        agents = list_agents(use_cache=True, session_override=session_override)
        return {
            "enabled": True,
            "available": True,
            "binary": binary,
            "version": ver,
            "error": None,
            "agents": agents,
        }
    except HerdrError as exc:
        return {
            "enabled": True,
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
    """Resolve a job's Herdr pane binding: 'bound', 'inferred', or 'unbound'."""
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
    if source not in ("visible", "recent", "recent-unwrapped", "detection"):
        source = "recent"
    if fmt not in ("text", "ansi"):
        fmt = "text"
    proc = _run_herdr(
        ["agent", "read", target, "--source", source, "--lines", str(max(10, min(lines, 1000))), "--format", fmt],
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

    # Check live agent state first so UI gets clean 409 conflicts
    agents = list_agents(use_cache=False, session_override=session_override)
    matched = next((a for a in agents if a["pane_id"] == target or a.get("name") == target), None)
    if matched is None:
        raise HerdrError(f"Agent pane '{target}' is not currently running in Herdr", code="agent_not_found", status_code=404)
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

    proc = _run_herdr(["agent", "prompt", target, clean_text], timeout=6.0, session_override=session_override)
    invalidate_agents_cache()
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 409 if code == "agent_blocked" else 502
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
    proc = _run_herdr(["agent", "send-keys", target, *clean_keys], timeout=5.0, session_override=session_override)
    invalidate_agents_cache()
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)
    return {"ok": True, "pane_id": target, "keys": clean_keys}


def focus_agent(target: str, *, session_override: str | None = None) -> dict[str, Any]:
    proc = _run_herdr(["agent", "focus", target], timeout=4.0, session_override=session_override)
    if proc.returncode != 0:
        code, msg = _extract_error_message(proc)
        status = 404 if "not_found" in code or "not found" in msg.lower() else 502
        raise HerdrError(msg, code=code, status_code=status)
    return {"ok": True, "pane_id": target}
