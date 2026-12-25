"""Tests for affected test discovery (Python + Vitest) and standalone `verify-suite`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

from factory_kit.adapters.verify import (
    CmdResult,
    _build_pytest_cmd,
    _build_vitest_related_cmd,
    run_dotnet_verify,
    run_node_ts_verify,
    run_python_ts_verify,
)
from factory_kit.affected import (
    discover_affected_dotnet_tests,
    discover_affected_js_tests,
    discover_affected_pytest_targets,
    discover_affected_vitest_targets,
)
from factory_kit.cli import main as cli_main
from factory_kit.config import resolve_project_slug


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_py_ts_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "landlord-admin"
    repo.mkdir()
    _git(repo, "init", "-b", "dev")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    # Backend layout
    be = repo / "backend"
    (be / "app" / "api" / "routes").mkdir(parents=True)
    (be / "app" / "services").mkdir(parents=True)
    (be / "app" / "repositories").mkdir(parents=True)
    (be / "tests").mkdir(parents=True)

    (be / "app" / "__init__.py").write_text("", encoding="utf-8")
    (be / "app" / "api" / "__init__.py").write_text("", encoding="utf-8")
    (be / "app" / "api" / "routes" / "__init__.py").write_text("", encoding="utf-8")
    (be / "app" / "services" / "__init__.py").write_text("", encoding="utf-8")
    (be / "app" / "repositories" / "__init__.py").write_text("", encoding="utf-8")

    (be / "app" / "repositories" / "file_repository.py").write_text("class FileRepo: pass\n", encoding="utf-8")
    (be / "app" / "services" / "files.py").write_text(
        "from app.repositories.file_repository import FileRepo\nclass FileService: pass\n",
        encoding="utf-8",
    )
    (be / "app" / "api" / "routes" / "files.py").write_text(
        "from app.services.files import FileService\nrouter = object()\n",
        encoding="utf-8",
    )
    (be / "app" / "api" / "routes" / "profile.py").write_text("router = object()\n", encoding="utf-8")
    (be / "app" / "main.py").write_text(
        "from app.api.routes import files, profile\ndef create_app(): return (files, profile)\n",
        encoding="utf-8",
    )

    (be / "tests" / "conftest.py").write_text("from app.main import create_app\n", encoding="utf-8")
    (be / "tests" / "test_file_service.py").write_text(
        "from app.services.files import FileService\ndef test_ok(): assert FileService\n",
        encoding="utf-8",
    )
    (be / "tests" / "test_files_api.py").write_text("def test_http(): assert True\n", encoding="utf-8")
    (be / "tests" / "test_profile.py").write_text("def test_profile(): assert True\n", encoding="utf-8")
    (be / "tests" / "test_app_startup.py").write_text("from app.main import create_app\ndef test_boot(): assert create_app\n", encoding="utf-8")

    # Frontend layout
    fe = repo / "frontend"
    (fe / "src" / "components").mkdir(parents=True)
    (fe / "package.json").write_text('{"name":"demo-fe"}\n', encoding="utf-8")
    (fe / "src" / "components" / "Button.tsx").write_text("export const Button = () => null;\n", encoding="utf-8")
    (fe / "src" / "components" / "Button.test.tsx").write_text("export {};\n", encoding="utf-8")

    # Factory config
    (repo / "factory").mkdir()
    (repo / "factory" / "config.json").write_text(
        json.dumps(
            {
                "project": {"slug": "hdxhome", "name": "HDXhome", "stack": "python-ts", "forge": "github"},
                "policy": {"base_branch": "dev"},
                "verify": {
                    "kind": "python-ts",
                    "scope": "affected",
                    "components": ["backend", "frontend"],
                    "pytest_workers": "3",
                    "vitest_workers": "50%",
                    "sequential_components": True,
                },
            }
        ),
        encoding="utf-8",
    )
    (repo / "factory" / "board.json").write_text(
        json.dumps({"jobs": [{"id": "001-file-fix", "title": "File fix", "stage": "build", "round": 1, "checks": []}]}),
        encoding="utf-8",
    )

    _git(repo, "add", "backend", "frontend")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_discover_affected_pytest_targets_import_graph_stem_and_hub_guard(tmp_path: Path) -> None:
    repo = _init_py_ts_repo(tmp_path)
    be = repo / "backend"

    # Changing file_repository -> hits test_file_service (2-hop import) & test_files_api (stem match)
    # Must NOT pull in test_profile (word-boundary guard) or test_app_startup (hub app.main guard)
    res = discover_affected_pytest_targets(be, ["app/repositories/file_repository.py"])
    assert res["total_test_files"] == 4
    assert "tests/test_file_service.py" in res["targets"]
    assert "tests/test_files_api.py" in res["targets"]
    assert "tests/test_profile.py" not in res["targets"]
    assert "tests/test_app_startup.py" not in res["targets"]

    # Always-include globs are respected
    res_always = discover_affected_pytest_targets(
        be,
        ["app/api/routes/profile.py"],
        always_include=["tests/test_app_startup.py"],
    )
    assert res_always["targets"] == ["tests/test_app_startup.py", "tests/test_profile.py"]
    assert res_always["reasons"]["always_include"] == 1

    # Alembic migration matching
    (be / "alembic" / "versions").mkdir(parents=True)
    (be / "tests" / "test_chat_inbox_index_migration.py").write_text("def test_m(): pass\n", encoding="utf-8")
    res_mig = discover_affected_pytest_targets(be, ["alembic/versions/9a8b7c6d_add_chat_inbox_index.py"])
    assert "tests/test_chat_inbox_index_migration.py" in res_mig["targets"]


def test_discover_affected_vitest_targets_filters_config_and_deleted(tmp_path: Path) -> None:
    repo = _init_py_ts_repo(tmp_path)
    fe = repo / "frontend"

    res = discover_affected_vitest_targets(
        fe,
        [
            "src/components/Button.tsx",
            "src/components/Deleted.tsx",
            "package.json",
            "README.md",
        ],
    )
    assert res["mode"] == "vitest-related"
    assert res["related_inputs"] == ["src/components/Button.tsx"]


def test_pytest_and_vitest_affected_commands(tmp_path: Path) -> None:
    # Single pytest target disables xdist (-n 0) to avoid worker spawn overhead
    cmd_single = _build_pytest_cmd(tmp_path / "j.xml", pytest_workers="4", targets=["tests/test_a.py"])
    assert cmd_single[cmd_single.index("-n") + 1] == "0"
    assert cmd_single[-1] == "tests/test_a.py"

    # Multiple targets keep requested workers
    cmd_multi = _build_pytest_cmd(tmp_path / "j.xml", pytest_workers="4", targets=["tests/test_a.py", "tests/test_b.py"])
    assert cmd_multi[cmd_multi.index("-n") + 1] == "4"
    assert cmd_multi[-2:] == ["tests/test_a.py", "tests/test_b.py"]

    vcmd = _build_vitest_related_cmd(tmp_path / "v.json", ["src/A.tsx"], vitest_workers="50%")
    assert vcmd[:5] == ["npx", "vitest", "related", "src/A.tsx", "--run"]
    assert "--passWithNoTests" in vcmd
    assert "--maxWorkers" in vcmd


def test_resolve_project_slug_prefers_config_over_dirname(tmp_path: Path) -> None:
    repo = _init_py_ts_repo(tmp_path)
    assert repo.name == "landlord-admin"
    assert resolve_project_slug(repo) == "hdxhome"


def test_run_python_ts_verify_affected_vs_full_and_verify_suite_cli(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    repo = _init_py_ts_repo(tmp_path)
    _git(repo, "checkout", "-b", "factory/001-file-fix")
    (repo / "backend" / "app" / "services" / "files.py").write_text(
        "from app.repositories.file_repository import FileRepo\nclass FileService:\n    ok = True\n",
        encoding="utf-8",
    )
    (repo / "frontend" / "src" / "components" / "Button.tsx").write_text(
        "export const Button = () => 'hi';\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "touch files and button")

    recorded_cmds: list[list[str]] = []

    def fake_run_cmd(cmd: list[str] | str, cwd: Path, timeout: int = 900, log_file: Path | None = None, shell: bool = False) -> CmdResult:
        cmd_list = cmd if isinstance(cmd, list) else [cmd]
        recorded_cmds.append(cmd_list)
        for arg in cmd_list:
            if arg.startswith("--junitxml="):
                Path(arg.split("=", 1)[1]).write_text('<testsuites><testsuite tests="2" failures="0" errors="0" skipped="0"/></testsuites>', encoding="utf-8")
            elif arg.startswith("--outputFile.json="):
                Path(arg.split("=", 1)[1]).write_text(
                    json.dumps({"success": True, "numPassedTests": 1, "numFailedTests": 0, "numPendingTests": 0, "testResults": []}),
                    encoding="utf-8",
                )
        return CmdResult(returncode=0, stdout="", stderr="", timed_out=False)

    monkeypatch.setattr("factory_kit.adapters.verify.runner.run_cmd", fake_run_cmd)
    monkeypatch.setattr("factory_kit.workflow.sync_repo_to_db", lambda _r: None)

    # 1. Default scope from factory/config.json -> affected (both backend pytest targets & frontend vitest related)
    res_aff = run_python_ts_verify(repo, "001-file-fix", repo, base_override="dev")
    assert res_aff["status"] == "PASS"
    assert res_aff["scope"] == "affected"
    assert res_aff["affected"]["backend"]["selected_count"] == 2
    assert res_aff["affected"]["frontend"]["mode"] == "vitest-related"

    pytest_calls = [c for c in recorded_cmds if c[:3] == ["uv", "run", "pytest"]]
    vitest_calls = [c for c in recorded_cmds if c[:2] == ["npx", "vitest"]]
    assert len(pytest_calls) == 1
    assert "tests/test_file_service.py" in pytest_calls[0]
    assert "tests/test_profile.py" not in pytest_calls[0]
    assert len(vitest_calls) == 1
    assert vitest_calls[0][:4] == ["npx", "vitest", "related", "src/components/Button.tsx"]

    verify_md = (repo / "factory" / "jobs" / "001-file-fix" / "verify.md").read_text(encoding="utf-8")
    assert "Scope: `affected`" in verify_md
    assert "2/4 test files" in verify_md

    # 2. Explicit standalone `factory-kit verify-suite --local --no-queue` runs FULL suite for all components
    recorded_cmds.clear()
    rc = cli_main(["--root", str(repo), "verify-suite", "--local", "--no-queue"])
    assert rc == 0
    suite_out = json.loads(capsys.readouterr().out)
    assert suite_out["status"] == "PASS"
    assert suite_out["scope"] == "full"
    assert (repo / "factory" / "suite-runs" / "latest.md").exists()
    assert "Scope: `full`" in (repo / "factory" / "suite-runs" / "latest.md").read_text(encoding="utf-8")

    full_pytest = [c for c in recorded_cmds if c[:3] == ["uv", "run", "pytest"]]
    full_vitest = [c for c in recorded_cmds if c[:2] == ["npx", "vitest"]]
    assert len(full_pytest) == 1
    assert not any(a.startswith("tests/") for a in full_pytest[0])
    assert len(full_vitest) == 1
    assert full_vitest[0][:3] == ["npx", "vitest", "run"]

    # 3. Remote `verify-suite --machine hd-ai` delegates with scope="full" and standalone_out
    captured_remote: dict[str, Any] = {}

    def fake_remote_verify(**kwargs: Any) -> dict[str, Any]:
        captured_remote.update(kwargs)
        out_dir = Path(kwargs["standalone_out"])
        (out_dir / "verify.md").write_text("VERDICT: PASS\n\nRemote full suite.\n", encoding="utf-8")
        return {"job_id": kwargs["job_id"], "status": "PASS", "scope": "full", "machine": kwargs["machine_id"]}

    with (
        patch("factory_kit.cli.verify_cmds.check_remote_machine", return_value={"online": True, "hc_machine": "hd-ai"}),
        patch("factory_kit.cli.verify_cmds.run_remote_verify", side_effect=fake_remote_verify),
    ):
        rc_rem = cli_main(["--root", str(repo), "verify-suite", "--machine", "hd-ai", "--components", "backend"])
    assert rc_rem == 0
    assert captured_remote["scope"] == "full"
    assert captured_remote["components_override"] == ["backend"]
    assert captured_remote["standalone_out"] is not None
    assert captured_remote["project_slug"] == "hdxhome"


def test_dotnet_affected_discovery_and_verify_suite(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    repo = tmp_path / "bps-demo"
    repo.mkdir()
    _git(repo, "init", "-b", "dev")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    (repo / "DeepSearch.sln").write_text("", encoding="utf-8")
    (repo / "src" / "DeepSearch" / "Services").mkdir(parents=True)
    (repo / "tests" / "DeepSearch.Tests" / "Services").mkdir(parents=True)
    (repo / "tests" / "DeepSearch.Tests" / "DeepSearch.Tests.csproj").write_text("<Project />\n", encoding="utf-8")
    (repo / "src" / "DeepSearch" / "Services" / "OrderService.cs").write_text(
        "public class OrderService { public int Count() => 1; }\n", encoding="utf-8"
    )
    (repo / "src" / "DeepSearch" / "Services" / "InvoiceService.cs").write_text(
        "public class InvoiceService { public int Count() => 1; }\n", encoding="utf-8"
    )
    (repo / "tests" / "DeepSearch.Tests" / "Services" / "OrderServiceTests.cs").write_text(
        "public class OrderServiceTests { [Fact] public void Works() { var s = new OrderService(); } }\n",
        encoding="utf-8",
    )
    (repo / "tests" / "DeepSearch.Tests" / "Services" / "InvoiceServiceTests.cs").write_text(
        "public class InvoiceServiceTests { [Fact] public void Works() { var s = new InvoiceService(); } }\n",
        encoding="utf-8",
    )
    (repo / "factory").mkdir()
    (repo / "factory" / "config.json").write_text(
        json.dumps(
            {
                "project": {"slug": "bps", "name": "BPS", "stack": "dotnet", "forge": "azure"},
                "policy": {"base_branch": "dev"},
                "verify": {
                    "kind": "dotnet",
                    "scope": "affected",
                    "solution": "DeepSearch.sln",
                    "test_project": "tests/DeepSearch.Tests/DeepSearch.Tests.csproj",
                },
            }
        ),
        encoding="utf-8",
    )
    (repo / "factory" / "board.json").write_text(
        json.dumps({"jobs": [{"id": "001-order", "title": "Order", "stage": "build", "round": 1, "checks": []}]}),
        encoding="utf-8",
    )
    _git(repo, "add", "DeepSearch.sln", "src", "tests")
    _git(repo, "commit", "-m", "initial")

    _git(repo, "checkout", "-b", "factory/001-order")
    (repo / "src" / "DeepSearch" / "Services" / "OrderService.cs").write_text(
        "public class OrderService { public int Count() => 2; }\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "update order service")

    aff = discover_affected_dotnet_tests(
        repo,
        "tests/DeepSearch.Tests/DeepSearch.Tests.csproj",
        ["src/DeepSearch/Services/OrderService.cs"],
    )
    assert aff["selected_classes"] == ["OrderServiceTests"]
    assert aff["filter_expr"] == "FullyQualifiedName~OrderServiceTests"

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str] | str, cwd: Path, timeout: int = 900, log_file: Path | None = None, shell: bool = False, env: Any = None) -> CmdResult:
        cl = cmd if isinstance(cmd, list) else [cmd]
        seen_cmds.append(cl)
        for arg in cl:
            if arg.startswith("trx;LogFileName="):
                Path(arg.split("=", 1)[1]).write_text(
                    '<TestRun id="1" xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
                    '<ResultSummary outcome="Completed"><Counters total="1" executed="1" passed="1" failed="0" error="0" timeout="0" /></ResultSummary>'
                    "</TestRun>",
                    encoding="utf-8",
                )
        return CmdResult(returncode=0, stdout="", stderr="", timed_out=False)

    monkeypatch.setattr("factory_kit.adapters.verify.runner.run_cmd", fake_run)
    monkeypatch.setattr("factory_kit.workflow.sync_repo_to_db", lambda _r: None)

    res_aff = run_dotnet_verify(repo, "001-order", repo, base_override="dev")
    assert res_aff["status"] == "PASS"
    assert res_aff["scope"] == "affected"
    test_calls = [c for c in seen_cmds if c[:2] == ["dotnet", "test"]]
    assert len(test_calls) == 1
    assert "--filter" in test_calls[0]
    assert "FullyQualifiedName~OrderServiceTests" in test_calls[0]

    # verify-suite runs full dotnet test without --filter
    seen_cmds.clear()
    rc = cli_main(["--root", str(repo), "verify-suite", "--local", "--no-queue"])
    assert rc == 0
    suite_out = json.loads(capsys.readouterr().out)
    assert suite_out["scope"] == "full"
    full_calls = [c for c in seen_cmds if c[:2] == ["dotnet", "test"]]
    assert len(full_calls) == 1
    assert "--filter" not in full_calls[0]


def test_node_ts_affected_discovery_and_verify_suite(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    repo = tmp_path / "echat-demo"
    repo.mkdir()
    _git(repo, "init", "-b", "dev")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    (repo / "server" / "src" / "lib").mkdir(parents=True)
    (repo / "server" / "src" / "tests").mkdir(parents=True)
    (repo / "client" / "src").mkdir(parents=True)
    (repo / "packages" / "branding").mkdir(parents=True)

    (repo / "server" / "src" / "lib" / "rbac.ts").write_text("export const canRead = () => true;\n", encoding="utf-8")
    (repo / "server" / "src" / "lib" / "billing.ts").write_text("export const charge = () => 1;\n", encoding="utf-8")
    (repo / "server" / "src" / "tests" / "rbac-check.test.ts").write_text(
        'import { canRead } from "../lib/rbac.js";\nexport { canRead };\n', encoding="utf-8"
    )
    (repo / "server" / "src" / "tests" / "billing.test.ts").write_text(
        'import { charge } from "../lib/billing.js";\nexport { charge };\n', encoding="utf-8"
    )
    (repo / "server" / "src" / "tests" / "crawl-e2e.test.ts").write_text("export {};\n", encoding="utf-8")
    (repo / "client" / "src" / "App.tsx").write_text("export const App = () => null;\n", encoding="utf-8")
    (repo / "client" / "src" / "App.test.tsx").write_text('import { App } from "./App";\nexport { App };\n', encoding="utf-8")

    (repo / "factory").mkdir()
    (repo / "factory" / "config.json").write_text(
        json.dumps(
            {
                "project": {"slug": "echat", "name": "eChat", "stack": "generic", "forge": "github"},
                "policy": {"base_branch": "dev"},
                "verify": {
                    "kind": "node-ts",
                    "scope": "affected",
                    "vitest_workers": "50%",
                    "components": [
                        {
                            "name": "server",
                            "dir": "server",
                            "env": {"AWS_PROFILE": "ewebinar-dev"},
                            "exclude_globs": ["src/tests/crawl-e2e.test.ts"],
                            "watch_globs": ["server/**", "packages/**"],
                        },
                        {
                            "name": "client",
                            "dir": "client",
                            "pre_checks": [["npm", "run", "lint"]],
                            "watch_globs": ["client/**", "packages/**"],
                        },
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    (repo / "factory" / "board.json").write_text(
        json.dumps({"jobs": [{"id": "001-rbac", "title": "RBAC", "stage": "build", "round": 1, "checks": []}]}),
        encoding="utf-8",
    )
    _git(repo, "add", "server", "client", "packages")
    _git(repo, "commit", "-m", "initial")

    _git(repo, "checkout", "-b", "factory/001-rbac")
    (repo / "server" / "src" / "lib" / "rbac.ts").write_text("export const canRead = () => false;\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "update rbac")

    aff = discover_affected_js_tests(
        repo / "server",
        ["src/lib/rbac.ts"],
        exclude_globs=["src/tests/crawl-e2e.test.ts"],
    )
    assert aff["total_test_files"] == 2
    assert aff["targets"] == ["src/tests/rbac-check.test.ts"]

    recorded: list[tuple[list[str], Path, Any]] = []

    def fake_run(cmd: list[str] | str, cwd: Path, timeout: int = 900, log_file: Path | None = None, shell: bool = False, env: Any = None) -> CmdResult:
        cl = cmd if isinstance(cmd, list) else [cmd]
        recorded.append((cl, cwd, env))
        for arg in cl:
            if arg.startswith("--outputFile.json="):
                Path(arg.split("=", 1)[1]).write_text(
                    json.dumps({"success": True, "numPassedTests": 2, "numFailedTests": 0, "numPendingTests": 0, "testResults": []}),
                    encoding="utf-8",
                )
        return CmdResult(returncode=0, stdout="", stderr="", timed_out=False)

    monkeypatch.setattr("factory_kit.adapters.verify.runner.run_cmd", fake_run)
    monkeypatch.setattr("factory_kit.workflow.sync_repo_to_db", lambda _r: None)

    # Affected run touches ONLY server (skips client completely!) and runs only rbac-check.test.ts with AWS_PROFILE
    res = run_node_ts_verify(repo, "001-rbac", repo, base_override="dev")
    assert res["status"] == "PASS"
    assert res["scope"] == "affected"
    assert len(recorded) == 1
    assert recorded[0][0][:4] == ["npx", "vitest", "run", "src/tests/rbac-check.test.ts"]
    assert recorded[0][2] == {"AWS_PROFILE": "ewebinar-dev"}

    # verify-suite runs FULL server + client (including client lint)
    recorded.clear()
    rc = cli_main(["--root", str(repo), "verify-suite", "--local", "--no-queue"])
    assert rc == 0
    suite_out = json.loads(capsys.readouterr().out)
    assert suite_out["scope"] == "full"
    cmds_only = [c for c, _cwd, _env in recorded]
    assert ["npm", "run", "lint"] in cmds_only
    vitest_calls = [c for c in cmds_only if c[:3] == ["npx", "vitest", "run"]]
    assert len(vitest_calls) == 2
    assert not any("rbac-check.test.ts" in c for c in vitest_calls)


def test_verify_fails_loudly_when_git_diff_base_is_missing(tmp_path: Path, monkeypatch: Any) -> None:
    """Missing base commit must NEVER silently become `changed=[]` -> false 0-second PASS."""
    monkeypatch.setattr("factory_kit.workflow.sync_repo_to_db", lambda _r: None)
    missing_base = "deadbeef" * 5

    # 1. python-ts
    (tmp_path / "py").mkdir()
    py_repo = _init_py_ts_repo(tmp_path / "py")
    res_py = run_python_ts_verify(py_repo, "001-file-fix", py_repo, base_override=missing_base)
    assert res_py["status"] == "FAIL"
    assert any("git diff" in e for e in res_py["pre_check_failures"])
    assert "VERDICT: FAIL" in (py_repo / "factory" / "jobs" / "001-file-fix" / "verify.md").read_text(encoding="utf-8")

    # 2. dotnet (affected scope)
    dn_repo = tmp_path / "dn"
    dn_repo.mkdir()
    _git(dn_repo, "init", "-b", "dev")
    _git(dn_repo, "config", "user.email", "test@example.com")
    _git(dn_repo, "config", "user.name", "Test")
    (dn_repo / "App.sln").write_text("", encoding="utf-8")
    (dn_repo / "factory").mkdir()
    (dn_repo / "factory" / "config.json").write_text(
        json.dumps(
            {
                "project": {"slug": "dn", "name": "DN", "stack": "dotnet", "forge": "github"},
                "policy": {"base_branch": "dev"},
                "verify": {"kind": "dotnet", "scope": "affected", "solution": "App.sln"},
            }
        ),
        encoding="utf-8",
    )
    (dn_repo / "factory" / "board.json").write_text(
        json.dumps({"jobs": [{"id": "001-dn", "title": "DN", "stage": "build", "round": 1, "checks": []}]}),
        encoding="utf-8",
    )
    _git(dn_repo, "add", "App.sln")
    _git(dn_repo, "commit", "-m", "init")
    res_dn = run_dotnet_verify(dn_repo, "001-dn", dn_repo, base_override=missing_base)
    assert res_dn["status"] == "FAIL"
    assert any("git diff" in e for e in res_dn["errors"])
    assert "VERDICT: FAIL" in (dn_repo / "factory" / "jobs" / "001-dn" / "verify.md").read_text(encoding="utf-8")

    # 3. node-ts
    nt_repo = tmp_path / "nt"
    nt_repo.mkdir()
    _git(nt_repo, "init", "-b", "dev")
    _git(nt_repo, "config", "user.email", "test@example.com")
    _git(nt_repo, "config", "user.name", "Test")
    (nt_repo / "server").mkdir()
    (nt_repo / "server" / "a.ts").write_text("export const x = 1;\n", encoding="utf-8")
    (nt_repo / "factory").mkdir()
    (nt_repo / "factory" / "config.json").write_text(
        json.dumps(
            {
                "project": {"slug": "nt", "name": "NT", "stack": "generic", "forge": "github"},
                "policy": {"base_branch": "dev"},
                "verify": {
                    "kind": "node-ts",
                    "scope": "affected",
                    "components": [{"name": "server", "dir": "server"}],
                },
            }
        ),
        encoding="utf-8",
    )
    (nt_repo / "factory" / "board.json").write_text(
        json.dumps({"jobs": [{"id": "001-nt", "title": "NT", "stage": "build", "round": 1, "checks": []}]}),
        encoding="utf-8",
    )
    _git(nt_repo, "add", "server")
    _git(nt_repo, "commit", "-m", "init")
    res_nt = run_node_ts_verify(nt_repo, "001-nt", nt_repo, base_override=missing_base)
    assert res_nt["status"] == "FAIL"
    assert any("git diff" in e for e in res_nt["pre_check_failures"])
    assert "VERDICT: FAIL" in (nt_repo / "factory" / "jobs" / "001-nt" / "verify.md").read_text(encoding="utf-8")
