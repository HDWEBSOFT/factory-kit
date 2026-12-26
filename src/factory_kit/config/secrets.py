"""Secret token resolution from environment variables, repo env files, and credentials.toml."""

from __future__ import annotations

import os
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

from factory_kit.config.global_cfg import get_credentials_path


def _read_token_from_env_file(path: Path, var_name: str) -> str | None:
    if not var_name or not path.exists() or not path.is_file():
        return None
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(var_name)}\s*=\s*(.*)$")
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        m = pattern.match(line)
        if not m:
            continue
        raw_val = m.group(1).strip()
        if not raw_val:
            return None
        try:
            parts = shlex.split(raw_val, comments=True)
        except ValueError:
            return None
        if len(parts) == 1 and parts[0]:
            return parts[0]
        return None
    return None


def resolve_tracker_token(
    tracker_cfg: dict[str, Any],
    project_slug: str | None = None,
    *,
    repo_root: Path | None = None,
) -> str | None:
    """Resolve tracker API token from env var, optional repo token_file, or ~/.factory-kit/credentials.toml."""
    provider = str(tracker_cfg.get("provider") or "").strip().lower()
    default_env_map = {
        "clickup": "CLICKUP_API_TOKEN",
        "linear": "LINEAR_API_KEY",
        "jira": "JIRA_API_TOKEN",
        "monday": "MONDAY_API_TOKEN",
    }
    token_env = str(tracker_cfg.get("token_env") or default_env_map.get(provider, "")).strip()
    if token_env:
        env_val = os.environ.get(token_env, "").strip()
        if env_val:
            return env_val

    fallback_env = default_env_map.get(provider)
    if fallback_env and fallback_env != token_env:
        env_val = os.environ.get(fallback_env, "").strip()
        if env_val:
            return env_val

    token_file = str(tracker_cfg.get("token_file") or "").strip()
    if token_file and token_env:
        tf_path = Path(token_file).expanduser()
        if not tf_path.is_absolute() and repo_root is not None:
            tf_path = (repo_root / tf_path).resolve()
        file_val = _read_token_from_env_file(tf_path, token_env)
        if file_val:
            return file_val
        if fallback_env and fallback_env != token_env:
            file_val = _read_token_from_env_file(tf_path, fallback_env)
            if file_val:
                return file_val

    creds_path = get_credentials_path()
    if not creds_path.exists():
        return None
    try:
        with creds_path.open("rb") as fh:
            creds = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return None

    tracker_section = creds.get("tracker")
    if isinstance(tracker_section, dict):
        if project_slug:
            proj_entry = tracker_section.get(project_slug)
            if isinstance(proj_entry, dict) and str(proj_entry.get("token") or "").strip():
                return str(proj_entry["token"]).strip()
            if isinstance(proj_entry, str) and proj_entry.strip():
                return proj_entry.strip()
        if provider:
            prov_entry = tracker_section.get(provider)
            if isinstance(prov_entry, dict) and str(prov_entry.get("token") or "").strip():
                return str(prov_entry["token"]).strip()
            if isinstance(prov_entry, str) and prov_entry.strip():
                return prov_entry.strip()

    if provider:
        top_entry = creds.get(provider)
        if isinstance(top_entry, dict) and str(top_entry.get("token") or "").strip():
            return str(top_entry["token"]).strip()
        if isinstance(top_entry, str) and top_entry.strip():
            return top_entry.strip()
    return None
