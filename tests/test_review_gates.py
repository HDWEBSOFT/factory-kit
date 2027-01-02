"""Reviewer selection, risk escalation and the format check must not skip silently."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from factory_kit.adapters.verify.python_ts import _run_py_ts_component_suite
from factory_kit.adapters.verify.runner import CmdResult
from factory_kit.workflow import (
    match_any,
    workflow_close_round,
    workflow_init_job,
    workflow_plan_review,
    workflow_risk_gate,
    workflow_set_review,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A python-ts repo that uses the preset globs."""
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk-home"))
    root = tmp_path / "repo"
    (root / "factory").mkdir(parents=True)
    (root / "factory" / "board.json").write_text(json.dumps({"jobs": []}), encoding="utf-8")
    (root / "factory" / "config.json").write_text(
        json.dumps({"project": {"slug": "sample", "stack": "python-ts", "forge": "github"}}), encoding="utf-8"
    )
    _git(root, "init", "-b", "dev")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    (root / ".gitignore").write_text("factory/\n.worktrees/\n.pr-evidence/\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")
    _git(root, "update-ref", "refs/remotes/origin/dev", "HEAD")
    return root


def _job(root: Path) -> tuple[str, Path]:
    job_id = workflow_init_job(root, slug="sample-job", title="Sample")["id"]
    (root / "factory" / "jobs" / job_id / "spec.md").write_text("# Spec\nUser-facing copy: no\n", encoding="utf-8")
    worktree = root / ".worktrees" / job_id
    _git(root, "worktree", "add", "--no-track", str(worktree), "-b", f"factory/{job_id}", "origin/dev")
    return job_id, worktree


def _commit(worktree: Path, *paths: str) -> None:
    for path in paths:
        target = worktree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{target.read_text(encoding='utf-8') if target.exists() else ''}x\n", encoding="utf-8")
    _git(worktree, "add", ".")
    _git(worktree, "commit", "-m", "change")


@pytest.mark.parametrize(
    ("path", "glob", "expected"),
    [
        ("backend/app/services/billing/invoice_generator.py", "*billing*", True),
        ("backend/app/services/auth_service.py", "*auth*", True),
        ("billing.py", "*billing*", True),
        ("backend/app/services/rental/contracts.py", "*billing*", False),
        ("deploy/prod/Dockerfile.api", "*Dockerfile*", True),
        (".github/workflows/deploy.yml", ".github/workflows/**", True),
        ("./.github/workflows/deploy.yml", ".github/workflows/**", True),
        (".gitlab-ci.yml", ".gitlab-ci.yml", True),
        # A glob with a slash stays anchored at the repository root.
        ("other/backend/app/mcp/server.py", "backend/app/mcp/**", False),
        ("frontend/src/a.tsx", "frontend/*.tsx", False),
    ],
)
def test_match_any(path: str, glob: str, expected: bool) -> None:
    assert match_any(path, [glob]) is expected


@pytest.mark.parametrize("path", ["backend/app/services/billing/generator.py", ".github/workflows/deploy.yml"])
def test_sensitive_paths_pick_security_and_escalate(repo: Path, path: str) -> None:
    job_id, worktree = _job(repo)
    _commit(worktree, path)

    plan = workflow_plan_review(repo, job_id, worktree, 1)
    assert plan["picked"] == ["principal", "security"]
    assert plan["sensitive_files"] == [path]

    for reviewer in plan["picked"]:
        workflow_set_review(repo, job_id, reviewer, "PASS")
    workflow_close_round(repo, job_id)
    gate = workflow_risk_gate(repo, job_id, worktree)
    assert gate["decision"] == "ESCALATE"
    assert any(path in trigger for trigger in gate["triggers"])


def test_screenshots_count_whatever_their_folder_is_called(repo: Path) -> None:
    job_id, worktree = _job(repo)
    _commit(worktree, "frontend/src/Form.tsx")
    shot = worktree / ".pr-evidence" / "short-task" / "runs" / "after" / "form.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(b"png")

    assert "uiux" in workflow_plan_review(repo, job_id, worktree, 1)["picked"]


def test_later_round_gives_the_real_reason_for_skipping_uiux(repo: Path) -> None:
    job_id, worktree = _job(repo)
    _commit(worktree, "frontend/src/Form.tsx")
    workflow_plan_review(repo, job_id, worktree, 1)
    workflow_set_review(repo, job_id, "principal", "CHANGES")
    workflow_close_round(repo, job_id)
    _commit(worktree, "frontend/src/Form.tsx")

    workflow_plan_review(repo, job_id, worktree, 2)
    skipped = (repo / "factory" / "jobs" / job_id / "round-2" / "skipped.md").read_text(encoding="utf-8")
    assert "uiux: no rendered screenshots available under .pr-evidence/" in skipped
    assert "no UI files" not in skipped


@pytest.mark.parametrize(
    ("changed", "reviewed_again"),
    [("backend/app/services/rooms.py", True), ("backend/tests/test_rooms.py", False)],
)
def test_principal_pass_is_reused_only_without_new_code(repo: Path, changed: str, reviewed_again: bool) -> None:
    job_id, worktree = _job(repo)
    _commit(worktree, "backend/app/services/billing/generator.py")
    workflow_plan_review(repo, job_id, worktree, 1)
    workflow_set_review(repo, job_id, "principal", "PASS")
    workflow_set_review(repo, job_id, "security", "CHANGES")
    workflow_close_round(repo, job_id)
    _commit(worktree, changed)

    plan = workflow_plan_review(repo, job_id, worktree, 2)
    assert ("principal" in plan["picked"]) is reviewed_again
    assert ("principal" in plan["reused_pass"]) is not reviewed_again


@pytest.mark.parametrize("scope", ["affected", "full"])
def test_verify_checks_the_format_of_changed_frontend_files(tmp_path: Path, monkeypatch: Any, scope: str) -> None:
    commands: list[list[str]] = []

    def fake_run_cmd(cmd: list[str], cwd: Path, **_: Any) -> CmdResult:
        commands.append(cmd)
        return CmdResult(1 if "prettier" in cmd else 0, "", "")

    monkeypatch.setattr("factory_kit.adapters.verify.runner.run_cmd", fake_run_cmd)
    frontend = tmp_path / "frontend"
    (frontend / "src").mkdir(parents=True)
    (frontend / "src" / "a.ts").write_text("x\n", encoding="utf-8")
    package = frontend / "package.json"
    package.write_text(json.dumps({"scripts": {"format:check": "prettier --check ."}}), encoding="utf-8")

    def format_checks(changed: list[str]) -> list[dict[str, Any]]:
        res = _run_py_ts_component_suite("frontend", frontend, tmp_path, scope=scope, changed_rel_files=changed)
        return [check for check in res["pre_checks"] if check["name"] == "format"]

    assert [check["exit_code"] for check in format_checks(["src/a.ts", "src/deleted.ts"])] == [1]
    assert ["npx", "prettier", "--check", "--ignore-unknown", "src/a.ts"] in commands
    assert format_checks(["src/deleted.ts"]) == []

    package.write_text(json.dumps({"scripts": {}}), encoding="utf-8")
    assert format_checks(["src/a.ts"]) == []
