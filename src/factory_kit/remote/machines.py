"""Remote machine configuration resolution, preflight health checks, and inspection."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import (
    HerdrError,
    get_machine_status,
    list_machines,
    resolve_herdr_backend,
)
from factory_kit.config import get_machines_config, load_remote_config


class RemoteExecutionError(RuntimeError):
    """Raised when a remote machine preflight, sync, or execution step fails."""


def _pkg_attr(name: str, fallback: Any) -> Any:
    """Resolve an attribute via the top-level `factory_kit.remote` package if loaded.

    Preserves compatibility with tests that monkeypatch `factory_kit.remote.<fn>`.
    """
    pkg = sys.modules.get("factory_kit.remote")
    if pkg is not None:
        return getattr(pkg, name, fallback)
    return fallback


def resolve_remote_machine(root: Path, machine_id: str) -> dict[str, Any]:
    """Merge global `[machines.<id>]` and project `remote.machines.<id>` settings."""
    clean_id = str(machine_id or "").strip()
    if not clean_id:
        raise ValueError("Machine ID cannot be empty")
    global_machines = get_machines_config()
    project_remote = load_remote_config(root)

    g_entry = global_machines.get(clean_id)
    p_entry = (project_remote.get("machines") or {}).get(clean_id)
    if p_entry is None or not str(p_entry.get("root_path") or "").strip():
        raise ValueError(
            f"Project '{root.name}' does not define remote.machines.{clean_id}.root_path in factory/config.json"
        )

    hc_machine = str((g_entry or {}).get("hc_machine") or clean_id).strip()
    fk_bin = (
        str(p_entry.get("factory_kit_bin") or "").strip()
        or str((g_entry or {}).get("factory_kit_bin") or "factory-kit").strip()
        or "factory-kit"
    )
    fallback_local = bool(
        (g_entry or {}).get("fallback_to_local", False) or project_remote.get("fallback_to_local", False)
    )
    return {
        "id": clean_id,
        "hc_machine": hc_machine,
        "root_path": str(p_entry["root_path"]).strip(),
        "warm_worktree": str(p_entry.get("warm_worktree") or ".worktrees/_verify-runner").strip(),
        "verify_max_concurrent": int((g_entry or {}).get("verify_max_concurrent") or 2),
        "dispatch_max_workers": int((g_entry or {}).get("dispatch_max_workers") or 2),
        "pytest_workers": (g_entry or {}).get("pytest_workers"),
        "vitest_workers": (g_entry or {}).get("vitest_workers"),
        "fallback_to_local": fallback_local,
        "factory_kit_bin": fk_bin,
        "global_configured": g_entry is not None,
    }


def check_remote_machine(root: Path, machine_id: str) -> dict[str, Any]:
    """Preflight check: config present, `hc` available, and remote machine online."""
    info = _pkg_attr("resolve_remote_machine", resolve_remote_machine)(root, machine_id)
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
    if not backend or backend[0] != "hc":
        return {
            **info,
            "hc_ready": False,
            "online": False,
            "status": "hc_unavailable",
            "error": "herdr-core (`hc`) is unavailable or disabled",
        }
    try:
        st = _pkg_attr("get_machine_status", get_machine_status)(info["hc_machine"])
    except HerdrError as exc:
        return {
            **info,
            "hc_ready": True,
            "online": False,
            "status": "error",
            "error": str(exc),
        }
    err: str | None = None
    if not st["configured"]:
        err = f"Machine '{info['hc_machine']}' is not configured in `hc machine ls` (run `hc machine add`)"
    elif not st["online"]:
        err = f"Machine '{info['hc_machine']}' is offline (status={st['status']})"
    return {
        **info,
        "hc_ready": True,
        "online": bool(st["online"]),
        "status": st["status"],
        "error": err,
    }


def inspect_all_machines(root: Path | None = None) -> dict[str, Any]:
    """Summarize configured global machines, project mappings, and live `hc machine ls` status."""
    backend = _pkg_attr("resolve_herdr_backend", resolve_herdr_backend)()
    hc_ready = bool(backend and backend[0] == "hc")
    live_by_name: dict[str, dict[str, Any]] = {}
    hc_error: str | None = None
    if hc_ready:
        try:
            for item in _pkg_attr("list_machines", list_machines)():
                live_by_name[item["name"]] = item
        except HerdrError as exc:
            hc_error = str(exc)

    g_machines = get_machines_config()
    p_remote = load_remote_config(root) if root is not None else {"verify_machine": "", "machines": {}}
    p_machines = p_remote.get("machines") or {}

    all_ids = sorted(set(g_machines.keys()) | set(p_machines.keys()) | set(live_by_name.keys()))
    rows: list[dict[str, Any]] = []
    for mid in all_ids:
        g = g_machines.get(mid) or {}
        p = p_machines.get(mid) or {}
        hc_name = str(g.get("hc_machine") or mid)
        live = live_by_name.get(hc_name)
        rows.append(
            {
                "id": mid,
                "hc_machine": hc_name,
                "online": bool(live["online"]) if live else False,
                "status": live["status"] if live else ("hc_unavailable" if not hc_ready else "not_in_hc"),
                "global_configured": mid in g_machines,
                "project_root_path": p.get("root_path"),
                "verify_max_concurrent": g.get("verify_max_concurrent"),
                "dispatch_max_workers": g.get("dispatch_max_workers"),
                "pytest_workers": g.get("pytest_workers"),
                "vitest_workers": g.get("vitest_workers"),
                "fallback_to_local": bool(g.get("fallback_to_local", False)),
            }
        )
    return {
        "hc_ready": hc_ready,
        "hc_error": hc_error,
        "project_verify_machine": p_remote.get("verify_machine") or "",
        "machines": rows,
    }
