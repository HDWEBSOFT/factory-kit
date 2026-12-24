"""Tests for global config section preservation and macOS launchd daemon helpers."""

from __future__ import annotations

import plistlib
from pathlib import Path

from factory_kit.config import (
    get_herdr_config,
    get_server_config,
    get_verify_queue_config,
    load_global_config,
    register_project_in_config,
    save_global_config,
)
from factory_kit.daemon import LAUNCHD_LABEL, build_launchd_plist, daemon_status


def test_global_config_preserves_phase1_sections(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / ".factory-kit"))
    save_global_config(
        {
            "database_url": f"sqlite:///{tmp_path}/custom.db",
            "server": {"host": "127.0.0.1", "port": 8899},
            "herdr": {
                "enabled": True,
                "binary": "herdr",
                "session": "work",
                "notify_stages": ["needs-human", "failed"],
                "notify_verify_fail": False,
                "notify_position": "top-right",
                "metadata_ttl_ms": 0,
            },
            "verify": {"max_concurrent": 2, "queue_poll_ms": 500},
            "projects": [],
        }
    )

    repo = tmp_path / "demo-repo"
    repo.mkdir()
    register_project_in_config(
        {
            "slug": "demo",
            "name": "Demo",
            "root_path": str(repo),
            "stack": "generic",
            "forge": "github",
            "base_branch": "origin/main",
        }
    )

    reloaded = load_global_config()
    assert len(reloaded["projects"]) == 1
    assert get_server_config() == {"host": "127.0.0.1", "port": 8899}
    hcfg = get_herdr_config()
    assert hcfg["session"] == "work"
    assert hcfg["notify_stages"] == ["needs-human", "failed"]
    assert hcfg["notify_verify_fail"] is False
    vcfg = get_verify_queue_config()
    assert vcfg == {"max_concurrent": 2, "queue_poll_ms": 500}


def test_build_launchd_plist_structure(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / ".factory-kit"))
    plist = build_launchd_plist(host="127.0.0.1", port=8787)
    encoded = plistlib.dumps(plist, fmt=plistlib.FMT_XML)
    decoded = plistlib.loads(encoded)

    assert decoded["Label"] == LAUNCHD_LABEL
    assert decoded["RunAtLoad"] is True
    assert decoded["KeepAlive"] == {"SuccessfulExit": False}
    assert "serve" in decoded["ProgramArguments"]
    assert "8787" in decoded["ProgramArguments"]
    assert ".local/bin" in decoded["EnvironmentVariables"]["PATH"]
    assert decoded["StandardOutPath"].endswith("server.stdout.log")
    assert decoded["StandardErrorPath"].endswith("server.stderr.log")


def test_daemon_status_uninstalled(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / ".factory-kit"))
    monkeypatch.setattr("factory_kit.daemon.get_plist_path", lambda: tmp_path / "missing.plist")
    monkeypatch.setattr("factory_kit.daemon._check_health", lambda *_a, **_kw: False)
    st = daemon_status(host="127.0.0.1", port=18787)
    assert st["installed"] is False
    assert st["running"] is False
    assert st["health_ok"] is False
    assert st["url"] == "http://127.0.0.1:18787"
