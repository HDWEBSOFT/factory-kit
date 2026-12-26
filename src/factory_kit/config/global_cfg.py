"""Global `~/.factory-kit/config.toml` management, defaults, and timestamp helpers."""

from __future__ import annotations

import copy
import datetime as dt
import os
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

DEFAULT_SERVER_CONFIG: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 8787,
}

DEFAULT_HERDR_CONFIG: dict[str, Any] = {
    "enabled": True,
    "binary": "auto",
    "session": "",
    "notify_stages": ["needs-human", "pr-open", "failed"],
    "notify_verify_fail": True,
    "notify_position": "bottom-right",
    "metadata_ttl_ms": 0,
}

DEFAULT_VERIFY_QUEUE_CONFIG: dict[str, Any] = {
    "max_concurrent": 1,
    "queue_poll_ms": 1000,
}

DEFAULT_DISPATCH_CONFIG: dict[str, Any] = {
    "max_active_workers": 2,
    "queue_poll_ms": 1000,
    "default_timeout_s": 1200,
    "startup_timeout_s": 60,
    "close_pane_on_done": True,
    "show_tab": False,
    "fallback_to_inline": False,
}

KNOWN_RUNTIME_KINDS: frozenset[str] = frozenset({"claude", "codex", "agy", "pi", "gemini", "custom"})


def utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today_str() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")


def get_home_dir() -> Path:
    env_home = os.environ.get("FACTORY_KIT_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".factory-kit").resolve()


def get_config_path() -> Path:
    return get_home_dir() / "config.toml"


def get_credentials_path() -> Path:
    return get_home_dir() / "credentials.toml"


def _toml_quote(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(item) for item in val) + "]"
    return _toml_quote(str(val))


def load_global_config() -> dict[str, Any]:
    cfg_path = get_config_path()
    if not cfg_path.exists():
        return {"projects": []}
    with cfg_path.open("rb") as fh:
        data = tomllib.load(fh)
    if "projects" not in data or not isinstance(data["projects"], list):
        data["projects"] = []
    return data


def get_server_config() -> dict[str, Any]:
    cfg = load_global_config()
    raw = cfg.get("server")
    merged = copy.deepcopy(DEFAULT_SERVER_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def get_herdr_config() -> dict[str, Any]:
    cfg = load_global_config()
    raw = cfg.get("herdr")
    merged = copy.deepcopy(DEFAULT_HERDR_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def get_verify_queue_config() -> dict[str, Any]:
    cfg = load_global_config()
    raw = cfg.get("verify")
    merged = copy.deepcopy(DEFAULT_VERIFY_QUEUE_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def get_dispatch_config() -> dict[str, Any]:
    cfg = load_global_config()
    raw = cfg.get("dispatch")
    merged = copy.deepcopy(DEFAULT_DISPATCH_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def _infer_runtime_kind(argv: list[str]) -> str:
    if not argv:
        return "custom"
    exe = Path(argv[0]).name.lower()
    if exe in ("claude", "hdclaude"):
        return "claude"
    if exe == "codex":
        return "codex"
    if exe in ("agy", "antigravity"):
        return "agy"
    if exe in ("pi", "hd-agent"):
        return "pi"
    if exe == "gemini":
        return "gemini"
    return "custom"


def get_runtimes_config() -> dict[str, dict[str, Any]]:
    """Return normalized [runtimes.<id>] definitions from ~/.factory-kit/config.toml."""
    cfg = load_global_config()
    raw = cfg.get("runtimes")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for rt_id, entry in raw.items():
        key = str(rt_id).strip()
        if not key or not isinstance(entry, dict):
            continue
        raw_argv = entry.get("argv")
        if isinstance(raw_argv, str):
            argv = shlex.split(raw_argv)
        elif isinstance(raw_argv, list):
            argv = [str(a) for a in raw_argv if str(a).strip()]
        else:
            argv = []
        kind = str(entry.get("kind") or "").strip().lower() or _infer_runtime_kind(argv)
        machine = str(entry.get("machine") or "").strip()
        timeout_raw = entry.get("timeout_s")
        timeout_s = int(timeout_raw) if isinstance(timeout_raw, (int, float)) and int(timeout_raw) > 0 else None
        raw_env = entry.get("env")
        env_map = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
        out[key] = {
            "id": key,
            "argv": argv,
            "kind": kind if kind in KNOWN_RUNTIME_KINDS else "custom",
            "machine": machine,
            "timeout_s": timeout_s,
            "env": env_map,
        }
    return out


def get_machines_config() -> dict[str, dict[str, Any]]:
    """Return normalized [machines.<id>] remote worker definitions from ~/.factory-kit/config.toml."""
    cfg = load_global_config()
    raw = cfg.get("machines")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for m_id, entry in raw.items():
        key = str(m_id).strip()
        if not key or not isinstance(entry, dict):
            continue
        hc_machine = str(entry.get("hc_machine") or key).strip()
        v_max = max(1, int(entry.get("verify_max_concurrent") or 2))
        d_max = max(1, int(entry.get("dispatch_max_workers") or 2))
        pw = str(entry.get("pytest_workers")).strip() if entry.get("pytest_workers") is not None else None
        vw = str(entry.get("vitest_workers")).strip() if entry.get("vitest_workers") is not None else None
        fk_bin = str(entry.get("factory_kit_bin") or "factory-kit").strip() or "factory-kit"
        out[key] = {
            "id": key,
            "hc_machine": hc_machine,
            "verify_max_concurrent": v_max,
            "dispatch_max_workers": d_max,
            "pytest_workers": pw or None,
            "vitest_workers": vw or None,
            "fallback_to_local": bool(entry.get("fallback_to_local", False)),
            "factory_kit_bin": fk_bin,
        }
    return out


def get_pricing_overrides() -> dict[str, dict[str, float]]:
    """Return optional `[pricing."<model>"]` USD/1M overrides from ~/.factory-kit/config.toml."""
    cfg = load_global_config()
    raw = cfg.get("pricing")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, float]] = {}
    for model_key, entry in raw.items():
        key = str(model_key or "").strip()
        if not key or not isinstance(entry, dict):
            continue
        parsed: dict[str, float] = {}
        for field in ("input", "cache_write", "cache_read", "output"):
            val = entry.get(field)
            if isinstance(val, (int, float)) and float(val) >= 0:
                parsed[field] = float(val)
        if "input" in parsed or "output" in parsed:
            out[key] = parsed
    return out


def save_global_config(cfg: dict[str, Any]) -> Path:
    home = get_home_dir()
    home.mkdir(parents=True, exist_ok=True)
    cfg_path = get_config_path()
    lines: list[str] = []
    db_url = cfg.get("database_url")
    if db_url:
        lines.append(f"database_url = {_toml_quote(str(db_url))}")
        lines.append("")

    for section_name in ("server", "herdr", "verify", "dispatch"):
        section = cfg.get(section_name)
        if isinstance(section, dict) and section:
            lines.append(f"[{section_name}]")
            for key, val in section.items():
                if val is not None and not isinstance(val, dict):
                    lines.append(f"{key} = {_toml_value(val)}")
            lines.append("")

    runtimes = cfg.get("runtimes")
    if isinstance(runtimes, dict):
        for rt_id, rt_cfg in runtimes.items():
            if not isinstance(rt_cfg, dict) or not rt_cfg:
                continue
            key_label = rt_id if re.match(r"^[A-Za-z0-9_-]+$", str(rt_id)) else _toml_quote(str(rt_id))
            lines.append(f"[runtimes.{key_label}]")
            nested_env: dict[str, Any] | None = None
            for key, val in rt_cfg.items():
                if val is None or key == "id":
                    continue
                if key == "env" and isinstance(val, dict):
                    if val:
                        nested_env = val
                    continue
                if isinstance(val, dict):
                    continue
                lines.append(f"{key} = {_toml_value(val)}")
            lines.append("")
            if nested_env:
                lines.append(f"[runtimes.{key_label}.env]")
                for ek, ev in nested_env.items():
                    if ev is not None:
                        lines.append(f"{ek} = {_toml_value(ev)}")
                lines.append("")

    machines = cfg.get("machines")
    if isinstance(machines, dict):
        for m_id, m_cfg in machines.items():
            if not isinstance(m_cfg, dict) or not m_cfg:
                continue
            key_label = m_id if re.match(r"^[A-Za-z0-9_-]+$", str(m_id)) else _toml_quote(str(m_id))
            lines.append(f"[machines.{key_label}]")
            for key, val in m_cfg.items():
                if val is None or key == "id" or isinstance(val, dict):
                    continue
                lines.append(f"{key} = {_toml_value(val)}")
            lines.append("")

    for proj in cfg.get("projects", []):
        lines.append("[[projects]]")
        for key in ("slug", "name", "root_path", "stack", "forge", "base_branch"):
            if proj.get(key) is not None:
                lines.append(f"{key} = {_toml_quote(str(proj[key]))}")
        lines.append("")

    content = "\n".join(lines).rstrip() + "\n" if lines else ""
    tmp = cfg_path.with_suffix(".toml.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, cfg_path)
    return cfg_path


def get_database_url() -> str:
    env_url = os.environ.get("FACTORY_KIT_DATABASE_URL")
    if env_url:
        return env_url
    cfg = load_global_config()
    if cfg.get("database_url"):
        return str(cfg["database_url"])
    db_path = get_home_dir() / "factory.db"
    return f"sqlite:///{db_path}"


def register_project_in_config(entry: dict[str, str]) -> Path:
    cfg = load_global_config()
    projects: list[dict[str, Any]] = list(cfg.get("projects", []))
    norm_root = str(Path(entry["root_path"]).resolve())
    new_entry = {
        "slug": entry["slug"],
        "name": entry["name"],
        "root_path": norm_root,
        "stack": entry["stack"],
        "forge": entry["forge"],
        "base_branch": entry["base_branch"],
    }
    replaced = False
    for idx, existing in enumerate(projects):
        if existing.get("slug") == new_entry["slug"] or str(Path(str(existing.get("root_path", ""))).resolve()) == norm_root:
            projects[idx] = new_entry
            replaced = True
            break
    if not replaced:
        projects.append(new_entry)
    cfg["projects"] = projects
    return save_global_config(cfg)
