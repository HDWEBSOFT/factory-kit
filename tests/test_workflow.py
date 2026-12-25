"""Tests for ported job-lifecycle workflow commands, plan-review, risk-gate, and known-failures."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from factory_kit import cli
from factory_kit.workflow import (
    workflow_add_check,
    workflow_check_evidence_ready,
    workflow_check_known_failures,
    workflow_check_spec_gate,
    workflow_close_round,
    workflow_init_job,
    workflow_lock_acquire,
    workflow_lock_record_pids,
    workflow_lock_release,
    workflow_plan_review,
    workflow_risk_gate,
    workflow_set_review,
    workflow_transition,
    workflow_update_check,
    workflow_verify_all,
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_dotnet_repo(root: Path) -> None:
    _git(root, "init", "-b", "dev")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    (root / "SampleApp.sln").write_text("", encoding="utf-8")
    (root / "README.md").write_text("base\n", encoding="utf-8")
    (root / "factory").mkdir(parents=True, exist_ok=True)
    (root / "factory" / "board.json").write_text(json.dumps({"jobs": []}), encoding="utf-8")
    (root / "factory" / "config.json").write_text(
        json.dumps(
            {
                "project": {"slug": "sample", "name": "Sample", "stack": "dotnet", "forge": "azure"},
                "policy": {"base_branch": "origin/dev", "e2e_enabled": False},
            }
        ),
        encoding="utf-8",
    )
    _git(root, "add", "README.md", "SampleApp.sln")
    _git(root, "commit", "-m", "init")
    _git(root, "update-ref", "refs/remotes/origin/dev", "HEAD")


def _wt(root: Path, job_id: str) -> Path:
    wt = root / ".worktrees" / job_id
    _git(root, "worktree", "add", "--no-track", str(wt), "-b", f"factory/{job_id}", "origin/dev")
    return wt


def test_spec_gate_plan_review_and_risk_gate_dotnet(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk-home"))
    _init_dotnet_repo(tmp_path)

    # 1. Idea slice with zero Q -> auto_ready=True
    j1 = workflow_init_job(tmp_path, slug="slice-one", title="Slice 1", idea_slug="feat-a", idea_n=1, idea_m=3)["id"]
    (tmp_path / "factory" / "jobs" / j1 / "spec.md").write_text(
        "# Spec\nUser-facing copy: no\n- [ ] AC1: done\n## Assumptions / questions\n- A1: choice\n",
        encoding="utf-8",
    )
    sg1 = workflow_check_spec_gate(tmp_path, j1)
    assert sg1["auto_ready"] is True

    # Open Q -> auto_ready=False
    (tmp_path / "factory" / "jobs" / j1 / "spec.md").write_text(
        "# Spec\n## Assumptions / questions\n- Q1: clarify?\n", encoding="utf-8"
    )
    assert workflow_check_spec_gate(tmp_path, j1)["auto_ready"] is False
    (tmp_path / "factory" / "jobs" / j1 / "spec.md").write_text("# Spec\nUser-facing copy: no\n", encoding="utf-8")

    # Standalone -> auto_ready=False
    j2 = workflow_init_job(tmp_path, slug="adhoc", title="Adhoc", feature="Fix ui")["id"]
    (tmp_path / "factory" / "jobs" / j2 / "spec.md").write_text("# Spec\nUser-facing copy: yes\n", encoding="utf-8")
    assert workflow_check_spec_gate(tmp_path, j2)["auto_ready"] is False

    # 2. Plan review round 1 & round 2 on standalone job touching .razor + controller
    wt2 = _wt(tmp_path, j2)
    (wt2 / "src" / "Components").mkdir(parents=True)
    (wt2 / "src" / "Controllers").mkdir(parents=True)
    (wt2 / "src" / "Components" / "Box.razor").write_text("<div/>\n", encoding="utf-8")
    (wt2 / "src" / "Controllers" / "ApiController.cs").write_text("class A {}\n", encoding="utf-8")
    _git(wt2, "add", ".")
    _git(wt2, "commit", "-m", "feat: ui and api")

    pr1 = workflow_plan_review(tmp_path, j2, wt2, 1)
    assert sorted(pr1["picked"]) == ["principal", "security", "uiux"]

    workflow_set_review(tmp_path, j2, "principal", "CHANGES")
    workflow_set_review(tmp_path, j2, "security", "PASS")
    workflow_set_review(tmp_path, j2, "uiux", "PASS")
    workflow_close_round(tmp_path, j2)

    (wt2 / "src" / "Services").mkdir(parents=True)
    (wt2 / "src" / "Services" / "Helper.cs").write_text("class H {}\n", encoding="utf-8")
    _git(wt2, "add", ".")
    _git(wt2, "commit", "-m", "fix: helper")

    pr2 = workflow_plan_review(tmp_path, j2, wt2, 2)
    assert pr2["picked"] == ["principal"]
    assert sorted(pr2["reused_pass"]) == ["security", "uiux"]

    workflow_set_review(tmp_path, j2, "principal", "PASS")
    workflow_close_round(tmp_path, j2)
    rg2 = workflow_risk_gate(tmp_path, j2, wt2)
    assert rg2["decision"] == "APPROVE", rg2

    # 3. NEEDS_HUMAN flag in review-principal.md escalates
    (tmp_path / "factory" / "jobs" / j2 / "round-2" / "review-principal.md").write_text(
        "VERDICT: PASS\nNEEDS_HUMAN: yes — trade-off call\n", encoding="utf-8"
    )
    rg2_nh = workflow_risk_gate(tmp_path, j2, wt2)
    assert rg2_nh["decision"] == "ESCALATE"

    # 4. ADR rules on slice 1 (with TEMPLATE bootstrap) vs middle slice vs non-idea
    wt1 = _wt(tmp_path, j1)
    (wt1 / "docs" / "adr").mkdir(parents=True)
    (wt1 / "docs" / "adr" / "0001-feat-a.md").write_text("# ADR\n", encoding="utf-8")
    (wt1 / "docs" / "adr" / "TEMPLATE.md").write_text("# T\n", encoding="utf-8")
    (wt1 / "docs" / "adr" / "README.md").write_text("# R\n", encoding="utf-8")
    _git(wt1, "add", ".")
    _git(wt1, "commit", "-m", "docs(adr): add")
    workflow_plan_review(tmp_path, j1, wt1, 1)
    workflow_set_review(tmp_path, j1, "principal", "PASS")
    workflow_close_round(tmp_path, j1)
    assert workflow_risk_gate(tmp_path, j1, wt1)["decision"] == "APPROVE"

    j_mid = workflow_init_job(tmp_path, slug="slice-mid", title="Slice 2", idea_slug="feat-a", idea_n=2, idea_m=3)["id"]
    wt_mid = _wt(tmp_path, j_mid)
    (wt_mid / "docs" / "adr").mkdir(parents=True)
    (wt_mid / "docs" / "adr" / "0001-feat-a.md").write_text("edited\n", encoding="utf-8")
    _git(wt_mid, "add", ".")
    _git(wt_mid, "commit", "-m", "docs(adr): mid edit")
    workflow_plan_review(tmp_path, j_mid, wt_mid, 1)
    workflow_set_review(tmp_path, j_mid, "principal", "PASS")
    workflow_close_round(tmp_path, j_mid)
    rg_mid = workflow_risk_gate(tmp_path, j_mid, wt_mid)
    assert rg_mid["decision"] == "ESCALATE"
    assert any("middle slice 2/3" in t for t in rg_mid["triggers"])


def test_checks_known_failures_and_cli_transition_warning(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk-home"))
    _init_dotnet_repo(tmp_path)
    j1 = workflow_init_job(tmp_path, slug="chk-job", title="Checks job")["id"]

    tr = workflow_transition(tmp_path, j1, stage="pr-open")
    assert "warning" in tr

    workflow_add_check(tmp_path, j1, "AC1", "Manual UI check", "Open app")
    workflow_add_check(tmp_path, j1, "AC2", "Eval check", "Run eval")
    assert workflow_update_check(tmp_path, j1, "AC1", "verified")["open_remaining"] == 1
    assert workflow_verify_all(tmp_path, j1)["open_remaining"] == 0

    # Sandbox PermissionError on global ~/.factory-kit/config.toml falls back cleanly to local board
    workflow_add_check(tmp_path, j1, "AC3", "Sandbox check", "Run in sandbox")
    workflow_add_check(tmp_path, j1, "AC4", "Sandbox check 2", "Run in sandbox")

    def _deny_config(_session):
        raise PermissionError("Operation not permitted: config.toml")

    monkeypatch.setattr("factory_kit.workflow.checks.sync_projects_from_config", _deny_config)
    res_one = workflow_update_check(tmp_path, j1, "AC3", "verified")
    assert res_one["open_remaining"] == 1
    assert res_one["db_sync_skipped"] is True
    res_all = workflow_verify_all(tmp_path, j1)
    assert res_all["verified_count"] == 1
    assert res_all["open_remaining"] == 0
    assert res_all["db_sync_skipped"] is True

    (tmp_path / "factory" / "known-failures.txt").write_text("SampleApp.Tests.Bar.One\n", encoding="utf-8")
    kf = workflow_check_known_failures(tmp_path, tests=["SampleApp.Tests.Bar.One", "SampleApp.Tests.Bar"])
    assert kf["known"] == ["SampleApp.Tests.Bar.One"]
    assert "SampleApp.Tests.Bar" in kf["file_matches"]

    assert cli.main(["--root", str(tmp_path), "check-spec-gate", j1]) == 0
    capsys.readouterr()


def test_evidence_readiness_and_app_locks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_KIT_HOME", str(tmp_path / "fk-home"))
    _init_dotnet_repo(tmp_path)

    j1 = workflow_init_job(tmp_path, slug="ui-job", title="UI job", ui=True)["id"]
    j2 = workflow_init_job(tmp_path, slug="other-job", title="Other job")["id"]

    # Empty / missing storageState -> ready=False
    ev_empty = workflow_check_evidence_ready(tmp_path)
    assert ev_empty["ready"] is False

    # Valid storageState -> ready=True
    session_file = tmp_path / "factory" / "sessions" / "admin.storage.json"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text(json.dumps({"cookies": [{"name": "sid", "value": "1"}], "origins": []}), encoding="utf-8")
    cfg = json.loads((tmp_path / "factory" / "config.json").read_text(encoding="utf-8"))
    cfg["evidence"] = {"storageState": {"admin": "factory/sessions/admin.storage.json"}}
    (tmp_path / "factory" / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    ev_ok = workflow_check_evidence_ready(tmp_path)
    assert ev_ok["ready"] is True
    assert ev_ok["valid_roles"] == ["admin"]

    # App lock acquire, conflict, record pids, release
    import os

    rc1, res1 = workflow_lock_acquire(tmp_path, j1, agent="factory-builder", owner_pid=os.getpid())
    assert rc1 == 0
    assert res1["locked"] is True

    rc_conflict, res_conflict = workflow_lock_acquire(tmp_path, j2, agent="factory-e2e", owner_pid=os.getpid())
    assert rc_conflict == 2
    assert res_conflict["locked"] is False

    rec = workflow_lock_record_pids(tmp_path, j1, [11111, 22222])
    assert rec["server_pids"] == [11111, 22222]

    rc_rel_fail, _ = workflow_lock_release(tmp_path, j2)
    assert rc_rel_fail == 2

    rc_rel, res_rel = workflow_lock_release(tmp_path, j1)
    assert rc_rel == 0
    assert res_rel["released"] is True
    assert not (tmp_path / "factory" / "app.lock").exists()
