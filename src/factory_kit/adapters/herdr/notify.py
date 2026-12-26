"""Herdr pane metadata labels, desktop notifications, and sidebar helpers."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys

from factory_kit.adapters.herdr.core import (
    HerdrError,
    _pkg_attr,
    _run_herdr,
    resolve_herdr_backend,
)
from factory_kit.config import get_herdr_config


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
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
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
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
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
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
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
    return _pkg_attr("notify", notify)(toast_title, toast_body, sound=sound)


def herdr_sidebar_snippet() -> str:
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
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
