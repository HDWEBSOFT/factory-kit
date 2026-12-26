"""Core Herdr CLI/backend discovery, process execution, and error handling."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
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


class HerdrError(RuntimeError):
    """Raised when a Herdr bridge command fails."""

    def __init__(self, message: str, code: str = "herdr_error", status_code: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _pkg_attr(name: str, fallback: Any) -> Any:
    """Resolve an attribute via the top-level `factory_kit.adapters.herdr` package if loaded.

    Preserves compatibility with tests that monkeypatch `factory_kit.adapters.herdr.<fn>`.
    """
    pkg = sys.modules.get("factory_kit.adapters.herdr")
    if pkg is not None:
        return getattr(pkg, name, fallback)
    return fallback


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
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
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
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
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


def _require_hc_backend() -> str:
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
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
