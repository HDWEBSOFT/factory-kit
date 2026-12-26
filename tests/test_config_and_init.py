"""Tests for project stack/forge detection, factory-kit init, and Claude global install."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from factory_kit import cli
from factory_kit.config import build_repo_config_dict, detect_project


def _git_init(repo: Path, remote_url: str, branch: str = "dev") -> None:
    subprocess.run(["git", "-C", str(repo), "init", "-b", branch], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", remote_url], check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "update-ref", f"refs/remotes/origin/{branch}", "HEAD"], check=True, capture_output=True)


def test_detect_dotnet_and_python_ts_and_generic(tmp_path: Path) -> None:
    dn = tmp_path / "dotnet-sample"
    dn.mkdir()
    _git_init(dn, "https://dev.azure.com/org/proj/_git/SampleApp", branch="dev")
    (dn / "SampleApp.sln").write_text("", encoding="utf-8")
    (dn / "tests" / "SampleApp.Tests").mkdir(parents=True)
    (dn / "tests" / "SampleApp.Tests" / "SampleApp.Tests.csproj").write_text("<Project/>", encoding="utf-8")
    d1 = detect_project(dn)
    assert d1["stack"] == "dotnet"
    assert d1["forge"] == "azure"
    assert d1["base_branch"] == "origin/dev"
    assert d1["solution"] == "SampleApp.sln"

    py = tmp_path / "py-ts-sample"
    py.mkdir()
    _git_init(py, "git@github.com:org/repo.git", branch="main")
    (py / "backend").mkdir()
    (py / "backend" / "pyproject.toml").write_text("[project]\nname='b'\n", encoding="utf-8")
    (py / "frontend").mkdir()
    (py / "frontend" / "package.json").write_text("{}", encoding="utf-8")
    d2 = detect_project(py)
    assert d2["stack"] == "python-ts"
    assert d2["forge"] == "github"
    assert d2["base_branch"] == "origin/main"

    gen = tmp_path / "generic-repo"
    gen.mkdir()
    d3 = detect_project(gen)
    assert d3["stack"] == "generic"
    assert d3["forge"] == "manual"


def test_init_idempotent_exclude_adr_and_local(tmp_path: Path, monkeypatch) -> None:
    home_dir = tmp_path / "fk-home"
    monkeypatch.setenv("FACTORY_KIT_HOME", str(home_dir))

    repo = tmp_path / "my-dotnet-app"
    repo.mkdir()
    _git_init(repo, "https://dev.azure.com/org/proj/_git/MyApp", branch="dev")
    (repo / "MyApp.sln").write_text("", encoding="utf-8")

    # Pre-seed board.json to verify init preserves existing jobs
    (repo / "factory").mkdir()
    (repo / "factory" / "board.json").write_text(
        json.dumps({"jobs": [{"id": "001-keep-me", "title": "Keep", "stage": "merged"}]}),
        encoding="utf-8",
    )

    rc = cli.main(["init", str(repo), "--with-adr", "--local"])
    assert rc == 0
    assert (repo / "factory" / "config.json").exists()
    assert (repo / "factory" / "project.md").exists()
    assert (repo / "docs" / "adr" / "TEMPLATE.md").exists()
    assert (repo / "docs" / "adr" / "README.md").exists()
    assert (repo / ".claude" / "agents" / "factory-principal.md").exists()
    assert (repo / ".claude" / "skills" / "factory" / "SKILL.md").exists()

    board = json.loads((repo / "factory" / "board.json").read_text(encoding="utf-8"))
    assert len(board["jobs"]) == 1
    assert board["jobs"][0]["id"] == "001-keep-me"

    exclude = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert "factory/" in exclude
    assert ".worktrees/" in exclude
    assert ".claude/" in exclude


def test_install_dry_run_and_symlinks(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude"
    assert cli.main(["install", "--claude-dir", str(claude_dir), "--dry-run"]) == 0
    assert not claude_dir.exists()

    assert cli.main(["install", "--claude-dir", str(claude_dir)]) == 0
    assert (claude_dir / "agents" / "factory-builder.md").is_symlink()
    assert (claude_dir / "skills" / "factory" / "SKILL.md").is_symlink()
    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    assert any(
        "factory-kit guard" in str(h.get("command", "")) or "factory_kit.cli guard" in str(h.get("command", ""))
        for entry in settings["hooks"]["PreToolUse"]
        for h in entry.get("hooks", [])
    )
    assert os.path.islink(claude_dir / "agents" / "factory-principal.md")


def test_install_antigravity_plugin(tmp_path: Path) -> None:
    agy_dir = tmp_path / "agy-plugin"
    assert cli.main(["install", "--target", "antigravity", "--antigravity-dir", str(agy_dir), "--dry-run"]) == 0
    assert not agy_dir.exists()

    assert cli.main(["install", "--target", "antigravity", "--antigravity-dir", str(agy_dir)]) == 0
    manifest = json.loads((agy_dir / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "factory-kit"
    assert set(manifest.keys()) <= {"name", "displayName", "version", "description", "repository", "suggestedPrompts"}

    hooks = json.loads((agy_dir / "hooks.json").read_text(encoding="utf-8"))
    cmd = hooks["factory-kit-guard"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "--runtime antigravity" in cmd
    skill_dst = agy_dir / "skills" / "factory" / "SKILL.md"
    assert skill_dst.is_file()
    assert not skill_dst.is_symlink()
    assert "/factory-kit:factory" in skill_dst.read_text(encoding="utf-8")
    assert (agy_dir / "agents" / "factory-builder.md").is_symlink()
    assert (agy_dir / "agents" / "factory-principal.md").is_symlink()

    for agent_path in sorted((agy_dir / "agents").glob("factory-*.md")):
        text = agent_path.read_text(encoding="utf-8")
        assert "subagent: true" in text
        assert "mainAgent: false" in text
        assert "tools: [" in text
        assert "write_file" in text
        assert "run_command" in text
        if agent_path.name == "factory-builder.md":
            assert "edit_file" in text


def test_detect_dotnet_slnx_multi_test_and_hybrid_frontend(tmp_path: Path) -> None:
    repo = tmp_path / "hybrid-app"
    repo.mkdir()
    _git_init(repo, "git@github.com:org/hybrid-app.git", branch="dev")
    (repo / "HybridApp.slnx").write_text("<Solution/>", encoding="utf-8")
    for proj in (
        "tests/HybridApp.UnitTests/HybridApp.UnitTests.csproj",
        "tests/HybridApp.ArchitectureTests/HybridApp.ArchitectureTests.csproj",
        "tests/HybridApp.ArchitectureTests/Fixtures/BrokenSample/HybridApp.Domain.csproj",
        "tests/HybridApp.IntegrationTests/HybridApp.IntegrationTests.csproj",
        "tests/HybridApp.TestSupport/HybridApp.TestSupport.csproj",
    ):
        p = repo / proj
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("<Project/>", encoding="utf-8")

    (repo / "frontend").mkdir()
    (repo / "frontend" / "package.json").write_text('{"name": "hybrid-fe"}', encoding="utf-8")

    detected = detect_project(repo)
    assert detected["stack"] == "dotnet"
    assert detected["forge"] == "github"
    assert detected["base_branch"] == "origin/dev"
    assert detected["solution"] == "HybridApp.slnx"
    assert detected["has_frontend"] is True
    assert detected["test_projects"] == [
        "tests/HybridApp.ArchitectureTests/HybridApp.ArchitectureTests.csproj",
        "tests/HybridApp.UnitTests/HybridApp.UnitTests.csproj",
    ]

    cfg = build_repo_config_dict(detected)
    assert cfg["verify"]["solution"] == "HybridApp.slnx"
    assert cfg["verify"]["test_projects"] == detected["test_projects"]
    assert cfg["verify"]["frontend_dir"] == "frontend"
    assert cfg["verify"]["frontend_commands"] == ["npm --prefix frontend test"]
    assert "frontend/**/*.tsx" in cfg["policy"]["ui_globs"]
    assert "frontend/tests/**" in cfg["policy"]["test_ignore_globs"]


def test_parse_agy_version_hook_compatibility() -> None:
    from factory_kit.cli.setup_cmds import _parse_agy_version

    assert _parse_agy_version("1.5.25") == ("1.5.25", False)
    assert _parse_agy_version("1.6.0") == ("1.6.0", True)
    assert _parse_agy_version("agy 1.6.4\n") == ("1.6.4", True)
    assert _parse_agy_version("2.0.1") == ("2.0.1", True)
    assert _parse_agy_version("") == (None, None)
