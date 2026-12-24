"""Install, inspect, and uninstall the optional Herdr.app Companion Mod."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import resolve_herdr_app_binary
from factory_kit.config import get_server_config

MOD_NAME = "factory-kit"
MOD_FILES = ("mod.json", "main.js")


def get_herdr_app_home(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("HERDR_APP_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".config" / "herdr-app").resolve()


def _mod_template_dir() -> Path:
    pkg_dir = Path(__file__).resolve().parent / "templates" / "herdr_mod"
    if pkg_dir.exists():
        return pkg_dir
    return Path(str(resources.files("factory_kit").joinpath("templates", "herdr_mod")))


def _default_api_base() -> str:
    srv = get_server_config()
    host = str(srv.get("host") or "127.0.0.1")
    port = int(srv.get("port") or 8787)
    return f"http://{host}:{port}"


def herdr_mod_status(herdr_app_home: str | Path | None = None) -> dict[str, Any]:
    home = get_herdr_app_home(herdr_app_home)
    mod_dir = home / "mods" / MOD_NAME
    installed = False
    api_base: str | None = None
    try:
        installed = (mod_dir / "main.js").is_file() and (mod_dir / "mod.json").is_file()
        cfg_file = mod_dir / "config.json"
        if installed and cfg_file.is_file():
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("apiBase"), str):
                api_base = raw["apiBase"]
    except OSError:
        installed = False

    return {
        "installed": installed,
        "mod_name": MOD_NAME,
        "herdr_app_home": str(home),
        "mod_dir": str(mod_dir),
        "api_base": api_base,
        "herdr_app_binary": resolve_herdr_app_binary(),
    }


def install_herdr_mod(
    *,
    herdr_app_home: str | Path | None = None,
    api_base: str | None = None,
    run_check: bool = True,
) -> dict[str, Any]:
    home = get_herdr_app_home(herdr_app_home)
    mod_dir = home / "mods" / MOD_NAME
    src_dir = _mod_template_dir()
    resolved_api_base = (api_base or _default_api_base()).strip().rstrip("/")

    mod_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for fname in MOD_FILES:
        src = src_dir / fname
        if not src.is_file():
            raise FileNotFoundError(f"Bundled Herdr mod template missing: {src}")
        dst = mod_dir / fname
        shutil.copyfile(src, dst)
        written.append(str(dst))

    cfg_path = mod_dir / "config.json"
    cfg_path.write_text(json.dumps({"apiBase": resolved_api_base}, indent=2) + "\n", encoding="utf-8")
    written.append(str(cfg_path))

    check_result: dict[str, Any] = {"ran": False, "ok": None, "output": ""}
    herdr_app_bin = resolve_herdr_app_binary()
    if run_check and herdr_app_bin:
        try:
            proc = subprocess.run(
                [herdr_app_bin, "check", str(mod_dir)],
                capture_output=True,
                text=True,
                timeout=20,
            )
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            check_result = {"ran": True, "ok": proc.returncode == 0, "output": combined}
        except (OSError, subprocess.SubprocessError) as exc:
            check_result = {"ran": True, "ok": False, "output": str(exc)}

    return {
        "installed": True,
        "mod_name": MOD_NAME,
        "mod_dir": str(mod_dir),
        "api_base": resolved_api_base,
        "files": written,
        "check": check_result,
        "usage": {
            "open_overlay": f"herdr-app do mod.open --name {MOD_NAME}",
            "open_tab": f'herdr-app do tab.new --name "Factory Kit" --mod {MOD_NAME}',
            "split_pane": f"herdr-app do pane.split --direction right --mod {MOD_NAME}",
        },
    }


def uninstall_herdr_mod(*, herdr_app_home: str | Path | None = None) -> dict[str, Any]:
    home = get_herdr_app_home(herdr_app_home)
    mod_dir = home / "mods" / MOD_NAME
    if mod_dir.name != MOD_NAME:
        raise ValueError(f"Refusing to remove unexpected directory: {mod_dir}")
    removed = False
    if mod_dir.exists():
        shutil.rmtree(mod_dir)
        removed = True
    return {
        "removed": removed,
        "mod_name": MOD_NAME,
        "mod_dir": str(mod_dir),
    }
