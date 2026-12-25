"""Tests for Phase 1.5 remote machine sync, Remote Verify, and Remote Agent Dispatch."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from factory_kit.config import (
    get_machines_config,
    load_remote_config,
    register_project_in_config,
    save_global_config,
)
from factory_kit.dispatch import dispatch_role, plan_route
from factory_kit.ingest import RepoBoardStore
from factory_kit.remote import (
    RemoteExecutionError,
    create_git_bundle,
    pull_builder_commits_from_remote,
    run_remote_verify,
    sync_worktree_to_remote,
)
from factory_kit.verify_queue import acquire_verify_slot, get_verify_queue_state
from factory_kit.workflow import workflow_init_job


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo_with_feature_commit(tmp_path: Path, name: str = "demo-repo") -> tuple[Path, Path, str, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "factory").mkdir(parents=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo / "factory" / "config.json").write_text(
        json.dumps(
            {
                "project": {"slug": name, "name": name, "stack": "generic", "forge": "manual"},
                "policy": {"base_branch": "dev"},
                "verify": {"kind": "generic", "commands": ["echo ok"]},
                "routing": {
                    "default_profile": "inline",
                    "profiles": {
                        "inline": {},
                        "remote-review": {"principal": "codex-remote"},
                        "remote-build": {"builder": "codex-remote"},
                    },
                },
                "remote": {
                    "verify_machine": "worker-box",
                    "machines": {
                        "worker-box": {
                            "root_path": "/srv/repos/demo-repo",
                            "warm_worktree": ".worktrees/_verify-runner",
                        }
                    },
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "chore: init")
    base_sha = _git(repo, "rev-parse", "HEAD")

    wt = repo / ".worktrees" / "001-demo"
    _git(repo, "worktree", "add", "-q", "-b", "factory/001-demo", str(wt), "dev")
    (wt / "app.txt").write_text("feature change\n", encoding="utf-8")
    _git(wt, "add", "app.txt")
    _git(wt, "commit", "-q", "-m", "feat: add app.txt")
    head_sha = _git(wt, "rev-parse", "HEAD")
    return repo, wt, base_sha, head_sha


def _setup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, fallback_to_local: bool = False) -> Path:
    home = tmp_path / "fk-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FACTORY_KIT_HOME", str(home))
    save_global_config(
        {
            "dispatch": {"max_active_workers": 2, "close_pane_on_done": True},
            "runtimes": {
                "codex-remote": {"argv": ["codex", "--no-daemon"], "kind": "codex", "machine": "worker-box"},
            },
            "machines": {
                "worker-box": {
                    "hc_machine": "worker-box",
                    "verify_max_concurrent": 2,
                    "dispatch_max_workers": 2,
                    "pytest_workers": "6",
                    "vitest_workers": "4",
                    "fallback_to_local": fallback_to_local,
                }
            },
            "projects": [],
        }
    )
    return home


def test_machines_config_persisted_across_project_register(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_home(tmp_path, monkeypatch)
    register_project_in_config(
        {
            "slug": "p1",
            "name": "p1",
            "root_path": str(tmp_path / "p1"),
            "stack": "generic",
            "forge": "manual",
            "base_branch": "origin/dev",
        }
    )
    machines = get_machines_config()
    assert "worker-box" in machines
    assert machines["worker-box"]["pytest_workers"] == "6"
    assert machines["worker-box"]["vitest_workers"] == "4"
    assert machines["worker-box"]["verify_max_concurrent"] == 2

    repo, _wt, _b, _h = _init_git_repo_with_feature_commit(tmp_path)
    rem = load_remote_config(repo)
    assert rem["verify_machine"] == "worker-box"
    assert rem["machines"]["worker-box"]["root_path"] == "/srv/repos/demo-repo"


def test_create_git_bundle_incremental_applies_to_clone(tmp_path: Path) -> None:
    repo, wt, base_sha, head_sha = _init_git_repo_with_feature_commit(tmp_path)
    bundle = create_git_bundle(wt, "dev")
    assert bundle["incremental"] is True
    assert bundle["head_sha"] == head_sha
    assert bundle["base_sha"] == base_sha
    assert bundle["size_bytes"] > 0

    # Clone at base commit only, then fetch incremental bundle
    remote_clone = tmp_path / "remote-clone"
    _git(tmp_path, "clone", "-q", "--branch", "dev", "--single-branch", str(repo), str(remote_clone))
    bpath = tmp_path / "in.bundle"
    bpath.write_bytes(bundle["bytes"])
    _git(remote_clone, "fetch", "-q", str(bpath), "HEAD")
    fetched = _git(remote_clone, "rev-parse", "FETCH_HEAD")
    assert fetched == head_sha


def test_per_machine_verify_slot_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_home(tmp_path, monkeypatch)
    with acquire_verify_slot("demo", "001-a", "/wt/a", max_concurrent=1, poll_ms=50) as local_slot:
        assert local_slot == 0
        with acquire_verify_slot(
            "demo",
            "002-b",
            "/wt/b",
            machine="worker-box",
            max_concurrent=2,
            poll_ms=50,
        ) as remote_slot:
            assert remote_slot == 0
            st_local = get_verify_queue_state()
            st_remote = get_verify_queue_state(machine="worker-box")
            assert len(st_local["active"]) == 1
            assert st_local["active"][0]["job_id"] == "001-a"
            assert len(st_remote["active"]) == 1
            assert st_remote["active"][0]["job_id"] == "002-b"
            assert st_remote["machine"] == "worker-box"


def test_run_remote_verify_syncs_runs_pulls_results_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(tmp_path, monkeypatch)
    repo, wt, _base_sha, head_sha = _init_git_repo_with_feature_commit(tmp_path)
    init_out = workflow_init_job(repo, slug="files-storage-key-index", title="Demo job", sync_db=False)
    job_id = init_out["id"]

    remote_files: dict[str, str] = {}
    calls: dict[str, list[Any]] = {"spawned": [], "killed": [], "exec": [], "written_bytes": []}

    monkeypatch.setattr("factory_kit.remote.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr(
        "factory_kit.remote.get_machine_status",
        lambda m: {"name": m, "configured": True, "online": True, "status": "connected", "raw": {}},
    )
    monkeypatch.setattr(
        "factory_kit.remote.write_remote_bytes",
        lambda m, p, data, **kw: calls["written_bytes"].append((m, p, len(data))),
    )

    def fake_write_file(m: str, p: str, content: str, **kw: Any) -> None:
        remote_files[p] = content

    def fake_read_file(m: str, p: str, **kw: Any) -> str:
        if p in remote_files:
            return remote_files[p]
        raise AssertionError(f"Unexpected missing remote file: {p}")

    def fake_exec(m: str, cmd: Any, **kw: Any) -> dict[str, Any]:
        calls["exec"].append((m, cmd))
        if isinstance(cmd, list) and cmd[:2] == ["sh", "-c"] and "rev-parse HEAD" in cmd[2]:
            return {"ok": True, "returncode": 0, "stdout": f"{head_sha}\n", "stderr": ""}
        if isinstance(cmd, list) and cmd[:2] == ["sh", "-c"] and "command -v" in cmd[2]:
            return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}
        return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}

    def fake_spawn(**kwargs: Any) -> dict[str, Any]:
        calls["spawned"].append(kwargs)
        # Simulate remote verify script producing verify.md, verify.log, verify-summary.json, verify.done
        script_path = kwargs["argv"][1]
        stage_dir = str(Path(script_path).parent)
        remote_files[f"{stage_dir}/verify.md"] = f"VERDICT: PASS\n\nRemote verified `{head_sha}`.\n"
        remote_files[f"{stage_dir}/verify.log"] = "=== remote pytest ===\n50 passed\n"
        remote_files[f"{stage_dir}/verify-summary.json"] = json.dumps(
            {
                "status": "PASS",
                "head_sha": head_sha,
                "regressions": [],
                "known_failures": 0,
                "pre_existing_unlisted": [],
                "duration_seconds": 12,
            }
        )
        remote_files[f"{stage_dir}/verify.done"] = "0\n"
        return {"address": "worker-box/t15", "name": kwargs["name"], "state": "live", "status": "working"}

    monkeypatch.setattr("factory_kit.remote.write_remote_file", fake_write_file)
    monkeypatch.setattr("factory_kit.remote.read_remote_file", fake_read_file)
    monkeypatch.setattr("factory_kit.remote.exec_remote", fake_exec)
    monkeypatch.setattr("factory_kit.remote.spawn_worker_terminal", fake_spawn)
    monkeypatch.setattr(
        "factory_kit.remote.wait_terminal",
        lambda t, **kw: {"ok": True, "reason": "finished", "status": "", "state": "finished"},
    )
    monkeypatch.setattr(
        "factory_kit.remote.get_terminal",
        lambda t, **kw: {"address": t, "state": "finished", "status": ""},
    )
    monkeypatch.setattr("factory_kit.remote.remote_path_exists", lambda m, p, **kw: p in remote_files)
    monkeypatch.setattr(
        "factory_kit.remote.kill_terminal",
        lambda t, **kw: calls["killed"].append(t) or {"ok": True, "address": t, "killed": True, "removed": True, "errors": []},
    )

    out = run_remote_verify(repo, job_id, wt, "worker-box", no_queue=True)
    assert out["status"] == "PASS"
    assert out["machine"] == "worker-box"
    assert out["remote_runner"] == "factory-kit"
    assert len(calls["written_bytes"]) == 1
    assert calls["spawned"][0]["machine"] == "worker-box"
    assert calls["killed"] == ["worker-box/t15"]
    # hc rejects names over 32 characters; the random token must survive shortening
    assert re.fullmatch(r"fkv-001-files-storage-[0-9a-f]{10}", calls["spawned"][0]["name"])
    assert len(calls["spawned"][0]["name"]) <= 32

    # Local artifacts and board.json updated
    local_md = repo / "factory" / "jobs" / job_id / "verify.md"
    local_log = repo / "factory" / "jobs" / job_id / "verify.log"
    assert local_md.exists() and "VERDICT: PASS" in local_md.read_text(encoding="utf-8")
    assert local_log.exists() and "50 passed" in local_log.read_text(encoding="utf-8")

    store = RepoBoardStore(repo, project_slug="demo-repo")
    job = store.get_job(job_id)
    assert job["verify"]["status"] == "PASS"
    assert job["verify"]["machine"] == "worker-box"

    # Verify remote script received machine's pytest_workers="6" and --uncapped-workers
    script_text = next(v for k, v in remote_files.items() if k.endswith("run-verify.sh"))
    assert "--pytest-workers" in script_text and "6" in script_text
    assert "--uncapped-workers" in script_text


def test_dispatch_remote_reviewer_and_pull_builder_commits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_home(tmp_path, monkeypatch)
    repo, wt, _base_sha, head_sha = _init_git_repo_with_feature_commit(tmp_path)
    init_out = workflow_init_job(repo, slug="demo", title="Demo job", profile="remote-review", sync_db=False)
    job_id = init_out["id"]

    # Create a spec.md locally so staging copies it
    (repo / "factory" / "jobs" / job_id / "spec.md").write_text("# Spec\n\n## Acceptance criteria\n- [ ] AC1\n", encoding="utf-8")

    monkeypatch.setattr("factory_kit.dispatch.routing.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr("factory_kit.remote.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr(
        "factory_kit.remote.get_machine_status",
        lambda m: {"name": m, "configured": True, "online": True, "status": "connected", "raw": {}},
    )

    plan = plan_route(repo, job_id)
    assert plan["ready"] is True
    assert plan["roles"]["principal"]["machine"] == "worker-box"

    remote_files: dict[str, str] = {}
    killed: list[str] = []
    sent: list[tuple[str, str]] = []
    wait_calls = {"n": 0}

    monkeypatch.setattr(
        "factory_kit.dispatch.runner.sync_worktree_to_remote",
        lambda m_info, src, base, **kw: {
            "remote_worktree": "/srv/repos/demo-repo/.worktrees/_verify-runner",
            "head_sha": head_sha,
            "bundle_bytes": 123,
            "incremental": True,
        },
    )
    monkeypatch.setattr(
        "factory_kit.dispatch.brief.write_remote_file",
        lambda m, p, c, **kw: remote_files.__setitem__(p, c),
    )
    monkeypatch.setattr(
        "factory_kit.dispatch.runner.write_remote_file",
        lambda m, p, c, **kw: remote_files.__setitem__(p, c),
    )
    monkeypatch.setattr(
        "factory_kit.dispatch.runner.read_remote_file",
        lambda m, p, **kw: remote_files[p],
    )
    monkeypatch.setattr(
        "factory_kit.dispatch.runner.remote_path_exists",
        lambda m, p, **kw: p in remote_files,
    )
    monkeypatch.setattr(
        "factory_kit.dispatch.runner.exec_remote",
        lambda m, cmd, **kw: {"ok": True, "returncode": 0, "stdout": "", "stderr": ""},
    )
    monkeypatch.setattr(
        "factory_kit.dispatch.runner.spawn_worker_terminal",
        lambda **kw: {"address": "worker-box/t88", "name": kw["name"], "state": "live", "status": "idle"},
    )
    monkeypatch.setattr(
        "factory_kit.dispatch.runner.get_terminal",
        lambda t, **kw: {"address": t, "state": "live", "status": "idle"},
    )

    def fake_send(t: str, text: str, **kw: Any) -> dict[str, Any]:
        sent.append((t, text))
        return {"ok": True, "address": t}

    def fake_wait(t: str, **kw: Any) -> dict[str, Any]:
        wait_calls["n"] += 1
        if wait_calls["n"] >= 2:
            # Find remote brief path to locate stage dir
            brief_key = next(k for k in remote_files if k.endswith(".brief.md"))
            stage_dir = str(Path(brief_key).parent)
            remote_files[f"{stage_dir}/job/round-1/review-principal.md"] = "VERDICT: PASS\n\nRemote review OK.\n"
            remote_files[f"{stage_dir}/r1-principal.done"] = "DONE\n"
        return {"ok": True, "reason": "settled", "status": "idle", "state": "live"}

    monkeypatch.setattr("factory_kit.dispatch.runner.send_terminal_text", fake_send)
    monkeypatch.setattr("factory_kit.dispatch.runner.wait_terminal", fake_wait)
    monkeypatch.setattr(
        "factory_kit.dispatch.runner.kill_terminal",
        lambda t, **kw: killed.append(t) or {"ok": True, "address": t, "killed": True, "removed": True, "errors": []},
    )

    res = dispatch_role(repo, job_id, role="principal", round_num=1, worktree=wt)
    assert res["ok"] is True
    assert res["machine"] == "worker-box"
    assert res["pane_id"] == "worker-box/t88"
    assert res["verdict_line"] == "VERDICT: PASS"
    assert killed == ["worker-box/t88"]
    assert any(k.endswith("/job/spec.md") for k in remote_files)
    assert (repo / "factory" / "jobs" / job_id / "round-1" / "review-principal.md").exists()

    # Now test real outbound git bundle pull-back for remote builder commits
    remote_wt = tmp_path / "sim-remote-wt"
    _git(tmp_path, "clone", "-q", str(wt), str(remote_wt))
    _git(remote_wt, "config", "user.email", "test@example.com")
    _git(remote_wt, "config", "user.name", "Test User")
    (remote_wt / "built_remotely.py").write_text("x = 1\n", encoding="utf-8")
    _git(remote_wt, "add", "built_remotely.py")
    _git(remote_wt, "commit", "-q", "-m", "feat: built on remote")
    remote_new_head = _git(remote_wt, "rev-parse", "HEAD")

    out_bundles: dict[str, bytes] = {}

    def fake_pull_exec(m: str, cmd: list[str], **kw: Any) -> dict[str, Any]:
        if cmd[:3] == ["git", "-C", str(remote_wt)] and cmd[3] == "rev-parse":
            return {"ok": True, "returncode": 0, "stdout": f"{remote_new_head}\n", "stderr": ""}
        if cmd[:3] == ["git", "-C", str(remote_wt)] and cmd[3:5] == ["bundle", "create"]:
            out_path = tmp_path / "real-out.bundle"
            _git(remote_wt, "bundle", "create", str(out_path), cmd[6])
            out_bundles[cmd[5]] = out_path.read_bytes()
            return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}
        return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr("factory_kit.remote.exec_remote", fake_pull_exec)
    monkeypatch.setattr("factory_kit.remote.read_remote_bytes", lambda m, p, **kw: out_bundles[p])

    pull_res = pull_builder_commits_from_remote(
        {"hc_machine": "worker-box"},
        str(remote_wt),
        wt,
        head_sha,
    )
    assert pull_res["commits_pulled"] == 1
    assert pull_res["new_head_sha"] == remote_new_head
    assert (wt / "built_remotely.py").exists()
    assert _git(wt, "rev-parse", "HEAD") == remote_new_head


def test_remote_verify_raises_when_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_home(tmp_path, monkeypatch, fallback_to_local=False)
    repo, wt, _b, _h = _init_git_repo_with_feature_commit(tmp_path)
    init_out = workflow_init_job(repo, slug="demo", title="Demo job", sync_db=False)
    monkeypatch.setattr("factory_kit.remote.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr(
        "factory_kit.remote.get_machine_status",
        lambda m: {"name": m, "configured": True, "online": False, "status": "needs_login", "raw": {}},
    )
    with pytest.raises(RemoteExecutionError, match="offline"):
        run_remote_verify(repo, init_out["id"], wt, "worker-box", no_queue=True)


def test_chunked_write_and_read_remote_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from factory_kit.adapters.herdr import read_remote_bytes, write_remote_bytes

    payload = bytes(range(256)) * 1000  # 256 KiB binary payload
    target = tmp_path / "out" / "big.bundle"
    chunk_calls: list[int] = []

    def fake_exec_remote(machine: str, cmd: list[str] | str, *, stdin_text: str | None = None, **kw: Any) -> dict[str, Any]:
        if stdin_text is not None:
            chunk_calls.append(len(stdin_text))
        assert isinstance(cmd, list)
        proc = subprocess.run(cmd, input=stdin_text, capture_output=True, text=True, check=False)
        return {"ok": proc.returncode == 0, "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    monkeypatch.setattr("factory_kit.adapters.herdr.exec_remote", fake_exec_remote)

    write_remote_bytes("hd-ai", str(target), payload, chunk_size=64 * 1024)
    assert target.exists()
    assert target.read_bytes() == payload
    assert len(chunk_calls) == 4
    # No single base64 chunk exceeds 90 KB (well under hc's 8 MB RPC limit)
    assert all(sz < 95_000 for sz in chunk_calls)

    read_back = read_remote_bytes("hd-ai", str(target), chunk_size=64 * 1024)
    assert read_back == payload


def test_create_git_bundle_with_remote_tips_handles_stale_remote_dev(tmp_path: Path) -> None:
    repo, wt, c1_sha, _c2_unused = _init_git_repo_with_feature_commit(tmp_path)
    # Clone remote when remote only knows C1 (old dev)
    remote_clone = tmp_path / "stale-remote"
    _git(tmp_path, "clone", "-q", "--branch", "dev", "--single-branch", str(repo), str(remote_clone))

    # Advance local dev to C2 (remote does NOT have C2!)
    (repo / "dev_only.txt").write_text("newer dev\n", encoding="utf-8")
    _git(repo, "add", "dev_only.txt")
    _git(repo, "commit", "-q", "-m", "feat: advance dev to C2")
    c2_sha = _git(repo, "rev-parse", "HEAD")

    # Create a new feature worktree off C2 with C3
    wt2 = repo / ".worktrees" / "002-new"
    _git(repo, "worktree", "add", "-q", "-b", "factory/002-new", str(wt2), "dev")
    (wt2 / "feat3.txt").write_text("feature 3\n", encoding="utf-8")
    _git(wt2, "add", "feat3.txt")
    _git(wt2, "commit", "-q", "-m", "feat: add C3")
    c3_sha = _git(wt2, "rev-parse", "HEAD")

    # Build delta bundle excluding only what stale remote has (C1)
    bundle = create_git_bundle(wt2, "dev", exclude_commits=[c1_sha])
    assert bundle["incremental"] is True
    assert bundle["already_present"] is False
    assert bundle["base_sha"] == c2_sha
    assert bundle["head_sha"] == c3_sha

    # Fetch into stale remote WITHOUT remote ever running `git fetch origin`
    bpath = tmp_path / "delta.bundle"
    bpath.write_bytes(bundle["bytes"])
    _git(remote_clone, "fetch", "-q", str(bpath), "HEAD")
    assert _git(remote_clone, "rev-parse", "FETCH_HEAD") == c3_sha
    # Both C2 (base_sha) and C3 (head_sha) are now in remote's object store!
    assert _git(remote_clone, "diff", "--name-only", f"{c2_sha}...{c3_sha}") == "feat3.txt"


def test_api_machines_and_combined_verify_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from factory_kit.server import create_app

    _setup_home(tmp_path, monkeypatch)
    repo, _wt, _b, _h = _init_git_repo_with_feature_commit(tmp_path)
    register_project_in_config(
        {
            "slug": "demo-repo",
            "name": "Demo Repo",
            "root_path": str(repo),
            "stack": "generic",
            "forge": "manual",
            "base_branch": "dev",
        }
    )

    monkeypatch.setattr("factory_kit.remote.resolve_herdr_backend", lambda: ("hc", "/usr/local/bin/hc"))
    monkeypatch.setattr(
        "factory_kit.remote.list_machines",
        lambda: [{"name": "worker-box", "status": "connected", "online": True, "raw": {}}],
    )

    db_url = f"sqlite:///{tmp_path / 'api-test.db'}"
    app = create_app(database_url=db_url, watch=False)
    with TestClient(app) as client:
        with acquire_verify_slot("demo-repo", "001-demo", "/wt/1", machine="worker-box", max_concurrent=2, poll_ms=50):
            r_m = client.get("/api/machines")
            assert r_m.status_code == 200
            data = r_m.json()
            assert data["hc_ready"] is True
            assert len(data["machines"]) == 1
            m = data["machines"][0]
            assert m["id"] == "worker-box"
            assert m["online"] is True
            assert m["pytest_workers"] == "6"
            assert m["projects"] == [
                {
                    "slug": "demo-repo",
                    "name": "Demo Repo",
                    "verify_default": True,
                    "root_path": "/srv/repos/demo-repo",
                }
            ]
            assert len(m["verify_queue"]["active"]) == 1
            assert m["verify_queue"]["active"][0]["job_id"] == "001-demo"

            r_q = client.get("/api/verify-queue")
            assert r_q.status_code == 200
            q_data = r_q.json()
            assert "worker-box" in q_data["remote_queues"]
            assert q_data["remote_queues"]["worker-box"]["active"][0]["job_id"] == "001-demo"


def test_sync_worktree_to_remote_updates_an_existing_runner_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second sync reuses the runner worktree, which has no FETCH_HEAD of its own."""
    _repo, wt, _base_sha, first_sha = _init_git_repo_with_feature_commit(tmp_path)
    remote = tmp_path / "remote"
    subprocess.run(["git", "clone", "-q", str(_repo), str(remote)], check=True)

    def local_exec(m: str, cmd: list[str], *, cwd: Any = None, **kw: Any) -> dict[str, Any]:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
        return {"ok": proc.returncode == 0, "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    monkeypatch.setattr("factory_kit.remote.exec_remote", local_exec)
    monkeypatch.setattr("factory_kit.remote.write_remote_bytes", lambda m, p, data, **kw: Path(p).write_bytes(data))
    machine = {"hc_machine": "box", "root_path": str(remote), "warm_worktree": ".worktrees/_verify-runner"}
    runner = remote / ".worktrees" / "_verify-runner"

    assert sync_worktree_to_remote(machine, wt, "dev")["head_sha"] == first_sha
    assert _git(runner, "rev-parse", "HEAD") == first_sha

    _git(wt, "commit", "-q", "--allow-empty", "-m", "second change")
    second_sha = _git(wt, "rev-parse", "HEAD")
    sync_worktree_to_remote(machine, wt, "dev")
    assert _git(runner, "rev-parse", "HEAD") == second_sha


def test_sync_worktree_includes_advanced_base_commit_when_branch_behind_dev(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When local dev advances after a job branched off (and remote doesn't have new dev yet),
    sync must transfer BOTH HEAD and the new base commit so `git diff <base_sha>...HEAD` succeeds on remote."""
    repo, wt, _initial_dev, job_head = _init_git_repo_with_feature_commit(tmp_path)
    remote = tmp_path / "remote-stale"
    subprocess.run(["git", "clone", "-q", str(repo), str(remote)], check=True)

    # Advance local `dev` (simulating another PR merging into dev after job branched off)
    (repo / "merged_other_job.txt").write_text("job 074 merged\n", encoding="utf-8")
    _git(repo, "add", "merged_other_job.txt")
    _git(repo, "commit", "-q", "-m", "merge job 074 into dev")
    new_dev_sha = _git(repo, "rev-parse", "dev")

    # Confirm remote does NOT have new_dev_sha yet
    pre_check = subprocess.run(
        ["git", "-C", str(remote), "cat-file", "-e", f"{new_dev_sha}^{{commit}}"],
        capture_output=True,
    )
    assert pre_check.returncode != 0

    def local_exec(m: str, cmd: list[str], *, cwd: Any = None, **kw: Any) -> dict[str, Any]:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
        return {"ok": proc.returncode == 0, "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    monkeypatch.setattr("factory_kit.remote.exec_remote", local_exec)
    monkeypatch.setattr("factory_kit.remote.write_remote_bytes", lambda m, p, data, **kw: Path(p).write_bytes(data))
    machine = {"hc_machine": "box", "root_path": str(remote), "warm_worktree": ".worktrees/_verify-runner"}
    runner = remote / ".worktrees" / "_verify-runner"

    sync_out = sync_worktree_to_remote(machine, wt, "dev")
    assert sync_out["head_sha"] == job_head
    assert sync_out["base_sha"] == new_dev_sha
    assert _git(runner, "rev-parse", "HEAD") == job_head

    # Both new_dev_sha and job_head exist on remote, so 3-dot diff succeeds and reports the job's real file!
    post_check = subprocess.run(
        ["git", "-C", str(remote), "cat-file", "-e", f"{new_dev_sha}^{{commit}}"],
        capture_output=True,
    )
    assert post_check.returncode == 0
    diff_files = _git(runner, "diff", "--name-only", f"{new_dev_sha}...HEAD").splitlines()
    assert diff_files == ["app.txt"]


def test_sync_worktree_persists_fk_sync_refs_so_second_sync_is_tiny_delta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When remote's refs/heads/dev is stale, first sync persists refs/fk-sync/* so
    subsequent syncs send only a tiny delta (~KB) instead of re-sending months of history."""
    repo = tmp_path / "local-repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-q", "-m", "initial")

    # Clone stale remote at initial commit
    remote = tmp_path / "remote-stale"
    subprocess.run(["git", "clone", "-q", str(repo), str(remote)], check=True)

    # Simulate 4 months of dev history with ~120 KB incompressible blob
    import os as _os

    (repo / "big_history.bin").write_bytes(_os.urandom(120 * 1024))
    _git(repo, "add", "big_history.bin")
    _git(repo, "commit", "-q", "-m", "months of dev commits")

    # Job 1 worktree branched off current dev
    wt1 = repo / ".worktrees" / "001-job"
    _git(repo, "worktree", "add", "-q", "-b", "factory/001-job", str(wt1), "dev")
    (wt1 / "job1.txt").write_text("job1 small change\n", encoding="utf-8")
    _git(wt1, "add", "job1.txt")
    _git(wt1, "commit", "-q", "-m", "job1")

    def local_exec(m: str, cmd: list[str], *, cwd: Any = None, **kw: Any) -> dict[str, Any]:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
        return {"ok": proc.returncode == 0, "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    monkeypatch.setattr("factory_kit.remote.exec_remote", local_exec)
    monkeypatch.setattr("factory_kit.remote.write_remote_bytes", lambda m, p, data, **kw: Path(p).write_bytes(data))
    machine = {"hc_machine": "box", "root_path": str(remote), "warm_worktree": ".worktrees/_verify-runner"}

    # First sync transfers the 120 KB history + job1 and pins refs/fk-sync/*
    sync1 = sync_worktree_to_remote(machine, wt1, "dev")
    assert sync1["bundle_bytes"] > 100 * 1024
    fk_refs = _git(remote, "for-each-ref", "--format=%(refname)", "refs/fk-sync").splitlines()
    assert "refs/fk-sync/head" in fk_refs
    assert "refs/fk-sync/base" in fk_refs

    # Job 2 worktree branched off same dev (adds 1 tiny file); remote's refs/heads/dev is STILL stale!
    wt2 = repo / ".worktrees" / "002-job"
    _git(repo, "worktree", "add", "-q", "-b", "factory/002-job", str(wt2), "dev")
    (wt2 / "job2.txt").write_text("job2 small change\n", encoding="utf-8")
    _git(wt2, "add", "job2.txt")
    _git(wt2, "commit", "-q", "-m", "job2")

    sync2 = sync_worktree_to_remote(machine, wt2, "dev")
    # Second sync must NOT re-send the 120 KB history — only the tiny delta!
    assert sync2["incremental"] is True
    assert sync2["bundle_bytes"] < 8 * 1024
    assert _git(remote / ".worktrees" / "_verify-runner", "rev-parse", "HEAD") == sync2["head_sha"]
