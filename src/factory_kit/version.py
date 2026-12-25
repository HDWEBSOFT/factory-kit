"""Version and commit SHA detection for local (editable) and remote (PEP 610 VCS) installs."""

from __future__ import annotations

import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from factory_kit import __version__


def _detect_git_repo_info(pkg_dir: Path) -> dict[str, Any] | None:
    """Detect commit SHA and dirty state when running from an editable git checkout."""
    # Expected layout: <repo>/src/factory_kit/version.py
    repo_root = pkg_dir.parent.parent
    if not (repo_root / ".git").exists():
        return None
    try:
        sha_proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if sha_proc.returncode != 0:
            return None
        commit = sha_proc.stdout.strip()
        st_proc = subprocess.run(
            ["git", "-C", str(repo_root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        dirty = bool(st_proc.returncode == 0 and st_proc.stdout.strip())
        return {
            "install_mode": "editable",
            "commit": commit,
            "dirty": dirty,
            "repo_root": str(repo_root),
        }
    except (OSError, subprocess.SubprocessError):
        return None


def _detect_pep610_direct_url() -> dict[str, Any] | None:
    """Read PEP 610 `direct_url.json` written by uv/pip for VCS or local wheel installs."""
    try:
        dist = importlib.metadata.distribution("factory-kit")
        raw = dist.read_text("direct_url.json")
    except Exception:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    vcs = data.get("vcs_info")
    if isinstance(vcs, dict):
        commit = str(vcs.get("commit_id") or "").strip() or None
        return {
            "install_mode": "vcs",
            "commit": commit,
            "dirty": False,
            "source_url": str(data.get("url") or "").strip() or None,
        }
    dir_info = data.get("dir_info")
    if isinstance(dir_info, dict):
        return {
            "install_mode": "editable" if dir_info.get("editable") else "local",
            "commit": None,
            "dirty": False,
            "source_url": str(data.get("url") or "").strip() or None,
        }
    return None


def get_version_info() -> dict[str, Any]:
    """Return structured version, commit SHA, dirty flag, and installation metadata."""
    pkg_dir = Path(__file__).resolve().parent
    git_info = _detect_git_repo_info(pkg_dir)
    pep610 = _detect_pep610_direct_url()

    commit: str | None = None
    dirty = False
    install_mode = "installed"
    source_url: str | None = None

    if git_info:
        commit = git_info.get("commit")
        dirty = bool(git_info.get("dirty"))
        install_mode = str(git_info.get("install_mode") or "editable")
        if pep610 and pep610.get("source_url"):
            source_url = pep610["source_url"]
    elif pep610:
        commit = pep610.get("commit")
        dirty = bool(pep610.get("dirty", False))
        install_mode = str(pep610.get("install_mode") or "installed")
        source_url = pep610.get("source_url")

    commit_short = commit[:7] if commit else None
    if commit_short:
        suffix = "+dirty" if dirty else ""
        display = f"{__version__} ({commit_short}{suffix})"
    else:
        display = __version__

    return {
        "version": __version__,
        "commit": commit,
        "commit_short": commit_short,
        "dirty": dirty,
        "display": display,
        "install_mode": install_mode,
        "package_path": str(pkg_dir),
        "python": sys.version.split()[0],
        "source_url": source_url,
    }


def format_version_string() -> str:
    return f"factory-kit {get_version_info()['display']}"


def check_remote_versions(
    local_info: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Inspect installed `factory-kit` versions on all configured remote `hc` machines."""
    from factory_kit.adapters.herdr import HerdrError, exec_remote, list_machines, resolve_herdr_backend
    from factory_kit.config import get_machines_config, load_remote_config

    local = local_info or get_version_info()
    local_short = local.get("commit_short")

    g_machines = get_machines_config()
    p_machines = (load_remote_config(root).get("machines") or {}) if root is not None else {}
    all_ids = sorted(set(g_machines.keys()) | set(p_machines.keys()))
    if not all_ids:
        return []

    backend = resolve_herdr_backend()
    hc_ready = bool(backend and backend[0] == "hc")
    live_by_name: dict[str, dict[str, Any]] = {}
    if hc_ready:
        try:
            for item in list_machines():
                live_by_name[item["name"]] = item
        except HerdrError:
            pass

    results: list[dict[str, Any]] = []
    for mid in all_ids:
        g = g_machines.get(mid) or {}
        p = p_machines.get(mid) or {}
        hc_name = str(g.get("hc_machine") or mid).strip()
        fk_bin = (
            str(p.get("factory_kit_bin") or "").strip()
            or str(g.get("factory_kit_bin") or "factory-kit").strip()
            or "factory-kit"
        )
        live = live_by_name.get(hc_name)
        online = bool(live and live.get("online"))
        if not online:
            results.append(
                {
                    "id": mid,
                    "hc_machine": hc_name,
                    "online": False,
                    "status": live["status"] if live else ("hc_unavailable" if not hc_ready else "offline"),
                    "version": None,
                    "commit": None,
                    "commit_short": None,
                    "display": None,
                    "in_sync": None,
                    "error": None,
                }
            )
            continue

        res = exec_remote(hc_name, [fk_bin, "version", "--json"], timeout=15.0)
        if res["ok"]:
            try:
                rinfo = json.loads(res["stdout"])
                r_short = rinfo.get("commit_short") or (str(rinfo.get("commit") or "")[:7] or None)
                in_sync: bool | None = None
                if local_short and r_short:
                    in_sync = (local_short == r_short) and not bool(local.get("dirty"))
                entry: dict[str, Any] = {
                    "id": mid,
                    "hc_machine": hc_name,
                    "online": True,
                    "status": "online",
                    "version": rinfo.get("version"),
                    "commit": rinfo.get("commit"),
                    "commit_short": r_short,
                    "display": rinfo.get("display") or rinfo.get("version"),
                    "in_sync": in_sync,
                    "error": None,
                }
                if in_sync is False:
                    entry["upgrade_cmd"] = (
                        f"hc exec --on {hc_name} -- /usr/local/bin/uv tool install --reinstall "
                        "git+https://github.com/HDWEBSOFT/factory-kit.git"
                    )
                results.append(entry)
                continue
            except json.JSONDecodeError:
                pass

        # Fallback for older remote installs that only have `--version`
        fb = exec_remote(hc_name, [fk_bin, "--version"], timeout=10.0)
        raw_out = (fb["stdout"] or fb["stderr"] or "").strip()
        results.append(
            {
                "id": mid,
                "hc_machine": hc_name,
                "online": True,
                "status": "online",
                "version": raw_out or None,
                "commit": None,
                "commit_short": None,
                "display": raw_out or "unknown",
                "in_sync": False if local_short else None,
                "error": None if fb["ok"] else (raw_out or f"Command `{fk_bin} --version` failed"),
                "upgrade_cmd": (
                    f"hc exec --on {hc_name} -- /usr/local/bin/uv tool install --reinstall "
                    "git+https://github.com/HDWEBSOFT/factory-kit.git"
                ),
            }
        )
    return results
