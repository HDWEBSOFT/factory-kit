"""macOS launchd background daemon helpers for `factory-kit serve`."""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from factory_kit.config import get_home_dir, get_server_config, load_global_config, save_global_config

LAUNCHD_LABEL = "dev.factory-kit.server"


def get_plist_path() -> Path:
    return (Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist").resolve()


def get_log_dir() -> Path:
    return get_home_dir() / "logs"


def _resolve_factory_kit_command(host: str, port: int, database_url: str | None = None) -> list[str]:
    fk_bin = shutil.which("factory-kit")
    if fk_bin:
        cmd = [str(Path(fk_bin).expanduser()), "serve", "--host", host, "--port", str(port)]
    else:
        cmd = [sys.executable, "-m", "factory_kit.cli", "serve", "--host", host, "--port", str(port)]
    if database_url:
        cmd.extend(["--database-url", database_url])
    return cmd


def _default_daemon_path_env() -> str:
    entries = [
        str((Path.home() / ".local" / "bin").resolve()),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    existing = os.environ.get("PATH", "")
    for part in existing.split(":"):
        if part and part not in entries:
            entries.append(part)
    return ":".join(entries)


def build_launchd_plist(
    host: str = "127.0.0.1",
    port: int = 8787,
    database_url: str | None = None,
    label: str = LAUNCHD_LABEL,
) -> dict[str, Any]:
    log_dir = get_log_dir()
    env_vars: dict[str, str] = {
        "PATH": _default_daemon_path_env(),
        "HOME": str(Path.home()),
    }
    if os.environ.get("FACTORY_KIT_HOME"):
        env_vars["FACTORY_KIT_HOME"] = str(get_home_dir())
    return {
        "Label": label,
        "ProgramArguments": _resolve_factory_kit_command(host, port, database_url=database_url),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 5,
        "WorkingDirectory": str(get_home_dir()),
        "EnvironmentVariables": env_vars,
        "StandardOutPath": str(log_dir / "server.stdout.log"),
        "StandardErrorPath": str(log_dir / "server.stderr.log"),
    }


def _check_health(host: str, port: int, timeout: float = 1.5) -> bool:
    url = f"http://{host}:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return int(resp.status) == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _launchctl_domain() -> str:
    return f"gui/{os.getuid()}"


def _parse_launchctl_pid(output: str) -> int | None:
    m = re.search(r"\bpid\s*=\s*(\d+)", output)
    return int(m.group(1)) if m else None


def daemon_status(host: str | None = None, port: int | None = None) -> dict[str, Any]:
    srv_cfg = get_server_config()
    eff_host = host or str(srv_cfg.get("host") or "127.0.0.1")
    eff_port = int(port or srv_cfg.get("port") or 8787)
    plist_path = get_plist_path()
    installed = plist_path.exists()
    pid: int | None = None
    launchd_state = "not-installed"

    if sys.platform == "darwin" and installed:
        proc = subprocess.run(
            ["launchctl", "print", f"{_launchctl_domain()}/{LAUNCHD_LABEL}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0:
            pid = _parse_launchctl_pid(proc.stdout)
            launchd_state = "running" if pid else "loaded"
        else:
            launchd_state = "unloaded"
    elif sys.platform != "darwin":
        launchd_state = "unsupported-platform"

    health_ok = _check_health(eff_host, eff_port)
    return {
        "platform": sys.platform,
        "label": LAUNCHD_LABEL,
        "plist_path": str(plist_path),
        "installed": installed,
        "launchd_state": launchd_state,
        "pid": pid,
        "running": bool(pid is not None or health_ok),
        "health_ok": health_ok,
        "url": f"http://{eff_host}:{eff_port}",
        "log_dir": str(get_log_dir()),
    }


def install_daemon(
    host: str | None = None,
    port: int | None = None,
    database_url: str | None = None,
    wait_seconds: float = 5.0,
) -> dict[str, Any]:
    if sys.platform != "darwin":
        raise RuntimeError("`factory-kit daemon install` is currently supported on macOS (launchd) only.")

    srv_cfg = get_server_config()
    eff_host = host or str(srv_cfg.get("host") or "127.0.0.1")
    eff_port = int(port or srv_cfg.get("port") or 8787)

    # Persist chosen server host/port in global config so `open` and `status` stay consistent.
    gcfg = load_global_config()
    gcfg["server"] = {"host": eff_host, "port": eff_port}
    save_global_config(gcfg)

    plist_path = get_plist_path()
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log_dir = get_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)

    plist_data = build_launchd_plist(host=eff_host, port=eff_port, database_url=database_url)
    tmp_path = plist_path.with_suffix(".plist.tmp")
    with tmp_path.open("wb") as fh:
        plistlib.dump(plist_data, fh, fmt=plistlib.FMT_XML)
    os.replace(tmp_path, plist_path)

    domain = _launchctl_domain()
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    boot = subprocess.run(
        ["launchctl", "bootstrap", domain, str(plist_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if boot.returncode != 0:
        raise RuntimeError(f"launchctl bootstrap failed: {(boot.stderr or boot.stdout).strip()}")

    deadline = time.monotonic() + max(0.5, wait_seconds)
    while time.monotonic() < deadline:
        if _check_health(eff_host, eff_port, timeout=1.0):
            break
        time.sleep(0.25)

    return daemon_status(host=eff_host, port=eff_port)


def uninstall_daemon() -> dict[str, Any]:
    if sys.platform != "darwin":
        raise RuntimeError("`factory-kit daemon uninstall` is currently supported on macOS (launchd) only.")

    plist_path = get_plist_path()
    domain = _launchctl_domain()
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    removed = False
    if plist_path.exists():
        plist_path.unlink()
        removed = True
    return {
        "label": LAUNCHD_LABEL,
        "plist_path": str(plist_path),
        "removed": removed,
    }


def restart_daemon(wait_seconds: float = 5.0) -> dict[str, Any]:
    if sys.platform != "darwin":
        raise RuntimeError("`factory-kit daemon restart` is currently supported on macOS (launchd) only.")

    plist_path = get_plist_path()
    if not plist_path.exists():
        raise FileNotFoundError(f"Daemon plist not found at {plist_path}; run `factory-kit daemon install` first.")

    domain = _launchctl_domain()
    proc = subprocess.run(
        ["launchctl", "kickstart", "-k", f"{domain}/{LAUNCHD_LABEL}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if proc.returncode != 0:
        # Fallback to bootout + bootstrap if service was unloaded
        subprocess.run(["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"], capture_output=True, check=False)
        boot = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if boot.returncode != 0:
            raise RuntimeError(f"launchctl restart failed: {(boot.stderr or boot.stdout).strip()}")

    srv_cfg = get_server_config()
    eff_host = str(srv_cfg.get("host") or "127.0.0.1")
    eff_port = int(srv_cfg.get("port") or 8787)
    deadline = time.monotonic() + max(0.5, wait_seconds)
    while time.monotonic() < deadline:
        if _check_health(eff_host, eff_port, timeout=1.0):
            break
        time.sleep(0.25)

    return daemon_status(host=eff_host, port=eff_port)


def read_daemon_logs(lines: int = 100, stream: str = "stderr") -> str:
    log_dir = get_log_dir()
    target = log_dir / ("server.stdout.log" if stream == "stdout" else "server.stderr.log")
    if not target.exists():
        return ""
    all_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(all_lines[-max(1, lines) :])


def open_dashboard(host: str | None = None, port: int | None = None) -> dict[str, Any]:
    st = daemon_status(host=host, port=port)
    if not st["health_ok"]:
        raise RuntimeError(
            f"Dashboard is not reachable at {st['url']}. Run `factory-kit daemon install` or `factory-kit serve` first."
        )
    if sys.platform == "darwin":
        subprocess.run(["open", st["url"]], check=False)
    return {"opened": True, "url": st["url"]}
