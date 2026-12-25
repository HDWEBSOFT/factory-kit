"""Tests for `factory-kit version`, commit SHA detection, and `--remotes` sync check."""

from __future__ import annotations

import json
from typing import Any

from factory_kit import __version__
from factory_kit.cli import main as cli_main
from factory_kit.version import check_remote_versions, get_version_info


def test_get_version_info_editable_and_pep610_fallback(monkeypatch: Any) -> None:
    # Real editable checkout in this repo detects git commit
    info = get_version_info()
    assert info["version"] == __version__
    assert info["install_mode"] == "editable"
    assert info["commit"] and len(info["commit"]) == 40
    assert info["commit_short"] == info["commit"][:7]
    assert info["commit_short"] in info["display"]

    # Simulate remote PEP 610 VCS wheel install (no .git directory present)
    monkeypatch.setattr("factory_kit.version._detect_git_repo_info", lambda _p: None)
    monkeypatch.setattr(
        "factory_kit.version._detect_pep610_direct_url",
        lambda: {
            "install_mode": "vcs",
            "commit": "abcdef1234567890abcdef1234567890abcdef12",
            "dirty": False,
            "source_url": "https://github.com/HDWEBSOFT/factory-kit.git",
        },
    )
    vcs_info = get_version_info()
    assert vcs_info["install_mode"] == "vcs"
    assert vcs_info["commit_short"] == "abcdef1"
    assert vcs_info["dirty"] is False
    assert vcs_info["display"] == f"{__version__} (abcdef1)"


def test_check_remote_versions_and_cli_version(monkeypatch: Any, capsys: Any) -> None:
    local = {
        "version": __version__,
        "commit": "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "commit_short": "1111111",
        "dirty": False,
        "display": f"{__version__} (1111111)",
        "install_mode": "editable",
        "package_path": "/tmp/pkg",
        "python": "3.12.0",
        "source_url": None,
    }
    monkeypatch.setattr(
        "factory_kit.config.get_machines_config",
        lambda: {
            "box-ok": {"hc_machine": "box-ok", "factory_kit_bin": "/opt/bin/factory-kit"},
            "box-old": {"hc_machine": "box-old", "factory_kit_bin": "/opt/bin/factory-kit"},
            "box-off": {"hc_machine": "box-off"},
        },
    )
    monkeypatch.setattr("factory_kit.adapters.herdr.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr(
        "factory_kit.adapters.herdr.list_machines",
        lambda: [
            {"name": "box-ok", "online": True, "status": "connected"},
            {"name": "box-old", "online": True, "status": "connected"},
            {"name": "box-off", "online": False, "status": "offline"},
        ],
    )

    def fake_exec(machine: str, cmd: list[str], **kw: Any) -> dict[str, Any]:
        if machine == "box-ok" and cmd[1:] == ["version", "--json"]:
            return {
                "ok": True,
                "returncode": 0,
                "stdout": json.dumps({"version": __version__, "commit": local["commit"], "commit_short": "1111111", "display": local["display"]}),
                "stderr": "",
            }
        if machine == "box-old" and cmd[1:] == ["version", "--json"]:
            return {"ok": False, "returncode": 2, "stdout": "", "stderr": "invalid choice: 'version'"}
        if machine == "box-old" and cmd[1:] == ["--version"]:
            return {"ok": True, "returncode": 0, "stdout": "factory-kit 0.1.0\n", "stderr": ""}
        return {"ok": False, "returncode": 1, "stdout": "", "stderr": "unexpected"}

    monkeypatch.setattr("factory_kit.adapters.herdr.exec_remote", fake_exec)

    remotes = check_remote_versions(local)
    by_id = {r["id"]: r for r in remotes}
    assert by_id["box-ok"]["in_sync"] is True
    assert by_id["box-old"]["in_sync"] is False
    assert "upgrade_cmd" in by_id["box-old"]
    assert by_id["box-off"]["online"] is False
    assert by_id["box-off"]["in_sync"] is None

    # CLI `factory-kit version --remotes --json`
    monkeypatch.setattr("factory_kit.cli.setup_cmds.get_version_info", lambda: local)
    monkeypatch.setattr("factory_kit.cli.setup_cmds.check_remote_versions", lambda _info, root=None: remotes)
    rc = cli_main(["version", "--remotes", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["commit_short"] == "1111111"
    assert len(out["remotes"]) == 3
