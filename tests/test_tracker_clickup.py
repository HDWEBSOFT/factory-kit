"""Tests for tracker core, managed-block merging, ClickUp adapter, sync engine, and API."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from factory_kit.adapters.tracker.base import merge_managed_block, render_managed_block
from factory_kit.config import register_project_in_config
from factory_kit.db.models import Project, TrackerLink
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import RepoBoardStore, ingest_all
from factory_kit.server import create_app
from factory_kit.tracker_sync import (
    inspect_project_tracker,
    link_entity_to_tracker,
    sync_project_tracker,
)
from factory_kit.workflow import workflow_init_job, workflow_transition


class FakeClickUpServer:
    """In-memory ClickUp API v2 mock that also simulates ClickUp stripping HTML comments."""

    def __init__(self, *, strip_html_comments: bool = True) -> None:
        self.strip_html_comments = strip_html_comments
        self.tasks: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self._seq = 100
        self.statuses = ["to do", "in review", "in progress", "pr open", "complete"]
        self.fail_next_error: int | None = None

    def _sanitize_markdown(self, md: str) -> str:
        if not self.strip_html_comments:
            return md
        import re

        return re.sub(r"<!--.*?-->\n?", "", md, flags=re.DOTALL)

    def seed_pm_task(self, task_id: str, name: str, markdown_description: str, status: str = "to do") -> None:
        self.tasks[task_id] = {
            "id": task_id,
            "name": name,
            "url": f"https://app.clickup.com/t/{task_id}",
            "status": {"status": status},
            "parent": None,
            "markdown_description": markdown_description,
            "tags": [],
        }

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("Authorization", "")
            if auth != "pk_test_secret_token":
                return httpx.Response(401, json={"err": "Token invalid", "ECODE": "OAUTH_025"})

            body = json.loads(request.content.decode("utf-8")) if request.content else None
            self.requests.append((request.method, request.url.path, body))

            if self.fail_next_error is not None:
                code = self.fail_next_error
                self.fail_next_error = None
                return httpx.Response(code, json={"err": f"Injected error {code}"})

            path = request.url.path
            if request.method == "GET" and path.startswith("/api/v2/team/") and path.endswith("/space"):
                return httpx.Response(200, json={"spaces": [{"id": "sp_1", "name": "HDXhome"}]})

            if request.method == "GET" and path == "/api/v2/space/sp_1/list":
                return httpx.Response(
                    200,
                    json={
                        "lists": [
                            {"id": "90123456", "name": "HDXhome Sprint", "task_count": 3, "statuses": [{"status": "to do"}]}
                        ]
                    },
                )

            if request.method == "GET" and path == "/api/v2/space/sp_1/folder":
                return httpx.Response(200, json={"folders": []})

            if request.method == "GET" and path.startswith("/api/v2/list/"):
                list_id = path.split("/")[-1]
                return httpx.Response(
                    200,
                    json={
                        "id": list_id,
                        "name": "HDXhome Sprint",
                        "statuses": [{"status": s} for s in self.statuses],
                        "folder": {"name": "Engineering"},
                        "space": {"name": "HDXhome"},
                        "task_count": len(self.tasks),
                    },
                )

            if request.method == "POST" and path.startswith("/api/v2/list/") and path.endswith("/task"):
                self._seq += 1
                tid = f"cu_{self._seq}"
                md = self._sanitize_markdown(str((body or {}).get("markdown_description") or ""))
                task = {
                    "id": tid,
                    "name": (body or {}).get("name", ""),
                    "url": f"https://app.clickup.com/t/{tid}",
                    "status": {"status": (body or {}).get("status") or "to do"},
                    "parent": (body or {}).get("parent"),
                    "markdown_description": md,
                    "tags": (body or {}).get("tags") or [],
                }
                self.tasks[tid] = task
                return httpx.Response(200, json=task)

            if request.method == "GET" and path.startswith("/api/v2/task/"):
                tid = path.split("/")[-1]
                task = self.tasks.get(tid)
                if task is None:
                    return httpx.Response(404, json={"err": "Task not found"})
                return httpx.Response(200, json=task)

            if request.method == "PUT" and path.startswith("/api/v2/task/"):
                tid = path.split("/")[-1]
                task = self.tasks.get(tid)
                if task is None:
                    return httpx.Response(404, json={"err": "Task not found"})
                if body:
                    if "name" in body:
                        task["name"] = body["name"]
                    if "markdown_description" in body:
                        task["markdown_description"] = self._sanitize_markdown(str(body["markdown_description"]))
                    if "status" in body:
                        task["status"] = {"status": body["status"]}
                    if "parent" in body:
                        task["parent"] = body["parent"]
                return httpx.Response(200, json=task)

            return httpx.Response(404, json={"err": f"Unhandled route {request.method} {path}"})

        return httpx.MockTransport(handler)


def _setup_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True) -> tuple[Path, str]:
    home = tmp_path / "factory-home"
    monkeypatch.setenv("FACTORY_KIT_HOME", str(home))
    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_test_secret_token")

    repo = tmp_path / "hdxhome"
    (repo / "factory" / "ideas").mkdir(parents=True)
    (repo / "docs" / "adr").mkdir(parents=True)

    cfg = {
        "project": {"slug": "hdxhome", "name": "HDXhome", "stack": "python-ts", "forge": "github"},
        "policy": {"base_branch": "origin/dev", "adr_dir": "docs/adr"},
        "tracker": {
            "provider": "clickup",
            "enabled": enabled,
            "list_id": "90123456",
            "token_env": "CLICKUP_API_TOKEN",
            "sync_mode": "auto",
            "sync_on": ["spec-review", "pr-open", "merged"],
            "collapse_single_slice": True,
            "tags": ["factory-kit"],
            "stage_map": {
                "spec": "to do",
                "spec-review": "in review",
                "build": "in progress",
                "pr-open": "pr open",
                "merged": "complete",
            },
        },
    }
    (repo / "factory" / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    register_project_in_config(
        {
            "slug": "hdxhome",
            "name": "HDXhome",
            "root_path": str(repo),
            "stack": "python-ts",
            "forge": "github",
            "base_branch": "origin/dev",
        }
    )
    return repo, f"sqlite:///{home / 'factory.db'}"


def test_merge_managed_block_preserves_pm_text_even_when_clickup_strips_comments() -> None:
    pm_intro = "# Business Goal\n\nCustomer asked for lead transfers.\n\n- Priority: High"
    block_v1 = render_managed_block("Stage: `spec-review`\n\n### Specification\nAC1: First draft")

    # First append onto PM task
    merged_v1 = merge_managed_block(pm_intro, block_v1)
    assert merged_v1.startswith(pm_intro)
    assert "<!-- factory-kit:begin -->" in merged_v1
    assert "AC1: First draft" in merged_v1

    # Simulate ClickUp stripping HTML comments and normalizing underscores to asterisks
    clickup_stored = merged_v1.replace("<!-- factory-kit:begin -->\n", "").replace("<!-- factory-kit:end -->", "")
    clickup_stored = clickup_stored.replace("_End of factory-kit sync_", "*End of factory-kit sync*")
    clickup_stored = clickup_stored.rstrip() + "\n\nPM footnote added later."

    # Second sync must replace ONLY the managed block and preserve BOTH intro and footnote
    block_v2 = render_managed_block("Stage: `pr-open`\n\n### Specification\nAC1: Final spec")
    merged_v2 = merge_managed_block(clickup_stored, block_v2)

    assert "Customer asked for lead transfers." in merged_v2
    assert "PM footnote added later." in merged_v2
    assert "AC1: Final spec" in merged_v2
    assert "AC1: First draft" not in merged_v2
    assert merged_v2.count("## Factory Kit Sync") == 1


    # Also verify ClickUp's real escaped HTML comment format + spaced horizontal rules (* * *)
    clickup_escaped = (
        f"{pm_intro}\n\n\\\\\n\n\\<!-- factory-kit:begin -->\n\n* * *\n\n"
        "## Factory Kit Sync\n\nOld body\n\n* * *\n\n_End of factory-kit sync_\n"
        "\\<!-- factory-kit:end -->\n\nPM footnote."
    )
    block_v3 = render_managed_block("Stage: `merged`\n\n### Specification\nAC1: Clean", include_html_comments=False)
    merged_v3 = merge_managed_block(clickup_escaped, block_v3)
    assert "Customer asked for lead transfers." in merged_v3
    assert "PM footnote." in merged_v3
    assert "<!--" not in merged_v3
    assert "\\\\" not in merged_v3
    assert "AC1: Clean" in merged_v3
    assert "Old body" not in merged_v3
    assert merged_v3.count("## Factory Kit Sync") == 1


def test_clickup_sync_multi_slice_single_slice_and_standalone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db_url = _setup_repo(tmp_path, monkeypatch)

    # Published multi-slice ADR
    (repo / "docs" / "adr" / "0012-lead-transfer.md").write_text(
        "# ADR-0012: Lead Transfer to Agent Workspace\n\n## Decision\nTransfer properties atomically.\n",
        encoding="utf-8",
    )
    # Single-slice draft ADR
    (repo / "factory" / "ideas" / "sponsor-codes.adr.md").write_text(
        "# Sponsor Codes Visible to Admins\n\n## Decision\nStore plaintext code alongside hash.\n",
        encoding="utf-8",
    )

    store = RepoBoardStore(repo, project_slug="hdxhome")
    store.create_job(
        {
            "id": "001-lead-role",
            "title": "Add lead_transfer_role column",
            "branch": "factory/001-lead-role",
            "worktree": ".worktrees/001-lead-role",
            "stage": "merged",
            "round": 1,
            "pr": "https://github.com/org/repo/pull/10",
            "idea": {"slug": "lead-transfer", "n": 1, "m": 2},
            "checks": [],
        }
    )
    store.create_job(
        {
            "id": "002-lead-ui",
            "title": "Add Transfer to Agent UI",
            "branch": "factory/002-lead-ui",
            "worktree": ".worktrees/002-lead-ui",
            "stage": "pr-open",
            "round": 1,
            "pr": "https://github.com/org/repo/pull/11",
            "idea": {"slug": "lead-transfer", "n": 2, "m": 2},
            "checks": [{"ac": "AC1", "text": "Transfer modal works", "how": "Click transfer", "status": "open"}],
        }
    )
    store.create_job(
        {
            "id": "003-sponsor-codes",
            "title": "Show sponsor codes in admin",
            "branch": "factory/003-sponsor-codes",
            "worktree": ".worktrees/003-sponsor-codes",
            "stage": "spec-review",
            "round": 0,
            "idea": {"slug": "sponsor-codes", "n": 1, "m": 1},
            "checks": [],
        }
    )
    store.create_job(
        {
            "id": "004-webhook-fix",
            "title": "Reject empty webhook secret",
            "branch": "factory/004-webhook-fix",
            "worktree": ".worktrees/004-webhook-fix",
            "stage": "build",
            "round": 1,
            "idea": None,
            "checks": [],
        }
    )

    for jid, text in [
        ("001-lead-role", "# Spec 001\n- [ ] AC1: role column exists"),
        ("002-lead-ui", "# Spec 002\n- [ ] AC1: transfer modal"),
        ("003-sponsor-codes", "# Spec 003\n- [ ] AC1: full code visible"),
        ("004-webhook-fix", "# Spec 004\n- [ ] AC1: empty secret returns 401"),
    ]:
        p = repo / "factory" / "jobs" / jid / "spec.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    fake = FakeClickUpServer()
    engine = create_db_engine(db_url)
    init_db(engine)

    with httpx.Client(transport=fake.transport()) as client:
        with session_scope(engine) as session:
            ingest_all(session)
            proj = session.execute(select(Project).where(Project.slug == "hdxhome")).scalar_one()

            # Inspect target list statuses
            info = inspect_project_tracker(proj, http_client=client)
            assert info["name"] == "HDXhome Sprint"
            assert "pr open" in info["statuses"]

            # Dry-run creates nothing remotely
            dry = sync_project_tracker(session, proj, dry_run=True, http_client=client)
            assert dry["dry_run"] is True
            assert dry["planned_count"] == 5  # 1 ADR parent + 2 subtasks + 1 combined 1/1 + 1 standalone
            assert len(fake.tasks) == 0

            # Real sync
            res = sync_project_tracker(session, proj, http_client=client)
            assert res["error_count"] == 0
            assert res["synced_count"] == 5
            assert len(fake.tasks) == 5

            # Verify parent ADR task + 2 subtasks
            by_key = {(item["entity_type"], item["entity_key"]): item for item in res["items"]}
            adr_item = by_key[("adr", "lead-transfer")]
            sub1 = by_key[("job", "001-lead-role")]
            sub2 = by_key[("job", "002-lead-ui")]
            assert sub1["mode"] == "subtask"
            assert sub2["mode"] == "subtask"
            assert sub1["parent_external_id"] == adr_item["external_id"]
            assert sub2["parent_external_id"] == adr_item["external_id"]

            adr_task = fake.tasks[adr_item["external_id"]]
            assert adr_task["name"] == "[ADR-0012] Lead Transfer to Agent Workspace"
            assert adr_task["parent"] is None
            assert "1/2 merged" in adr_task["markdown_description"]
            assert "Transfer properties atomically." in adr_task["markdown_description"]

            sub2_task = fake.tasks[sub2["external_id"]]
            assert sub2_task["parent"] == adr_item["external_id"]
            assert sub2_task["status"]["status"] == "pr open"
            assert "AC1: transfer modal" in sub2_task["markdown_description"]
            assert "Verification Checks" in sub2_task["markdown_description"]

            # Verify single-slice 1/1 collapsed into 1 combined task with BOTH ADR and Spec
            combined_item = by_key[("job", "003-sponsor-codes")]
            assert combined_item["mode"] == "combined-adr-spec"
            assert ("adr", "sponsor-codes") not in by_key
            combined_task = fake.tasks[combined_item["external_id"]]
            assert combined_task["parent"] is None
            assert "Store plaintext code alongside hash." in combined_task["markdown_description"]
            assert "AC1: full code visible" in combined_task["markdown_description"]

            # Verify standalone job is top-level task with Spec
            standalone_item = by_key[("job", "004-webhook-fix")]
            assert standalone_item["mode"] == "standalone"
            standalone_task = fake.tasks[standalone_item["external_id"]]
            assert standalone_task["parent"] is None
            assert standalone_task["status"]["status"] == "in progress"
            assert "AC1: empty secret returns 401" in standalone_task["markdown_description"]

            # Second sync is a zero-write no-op (SHA unchanged)
            req_count_before = len(fake.requests)
            res2 = sync_project_tracker(session, proj, http_client=client)
            assert res2["synced_count"] == 0
            assert res2["unchanged_count"] == 5
            assert len(fake.requests) == req_count_before


def test_link_existing_pm_task_appends_and_updates_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db_url = _setup_repo(tmp_path, monkeypatch)
    store = RepoBoardStore(repo, project_slug="hdxhome")
    store.create_job(
        {
            "id": "010-pm-ticket",
            "title": "Fix billing rounding",
            "branch": "factory/010-pm-ticket",
            "worktree": ".worktrees/010-pm-ticket",
            "stage": "spec-review",
            "round": 0,
            "idea": None,
            "checks": [],
        }
    )
    spec_path = repo / "factory" / "jobs" / "010-pm-ticket" / "spec.md"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text("# Spec v1\n- [ ] AC1: Round half up", encoding="utf-8")

    fake = FakeClickUpServer(strip_html_comments=True)
    fake.seed_pm_task("pm_999", "PM Billing Rounding Request", "Customer reported 1 VND rounding diff.")

    engine = create_db_engine(db_url)
    init_db(engine)

    with httpx.Client(transport=fake.transport()) as client:
        with session_scope(engine) as session:
            ingest_all(session)
            proj = session.execute(select(Project).where(Project.slug == "hdxhome")).scalar_one()

            link_entity_to_tracker(
                session,
                proj,
                entity_type="job",
                entity_key="010-pm-ticket",
                external_id="pm_999",
            )
            res1 = sync_project_tracker(session, proj, job_id="010-pm-ticket", http_client=client)
            assert res1["synced_count"] == 1
            assert fake.tasks["pm_999"]["name"] == "PM Billing Rounding Request"
            assert "Customer reported 1 VND rounding diff." in fake.tasks["pm_999"]["markdown_description"]
            assert "AC1: Round half up" in fake.tasks["pm_999"]["markdown_description"]

            # Update spec and re-sync -> replaces managed section cleanly despite stripped HTML comments
            spec_path.write_text("# Spec v2\n- [ ] AC1: Round half even", encoding="utf-8")
            res2 = sync_project_tracker(session, proj, job_id="010-pm-ticket", http_client=client)
            assert res2["synced_count"] == 1
            desc = fake.tasks["pm_999"]["markdown_description"]
            assert "Customer reported 1 VND rounding diff." in desc
            assert "AC1: Round half even" in desc
            assert "AC1: Round half up" not in desc
            assert desc.count("## Factory Kit Sync") == 1


def test_auto_sync_on_transition_never_blocks_workflow_on_tracker_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db_url = _setup_repo(tmp_path, monkeypatch)
    created = workflow_init_job(repo, slug="auto-sync-test", title="Auto sync test", feature="Test feature")
    job_id = created["id"]
    spec_path = repo / "factory" / "jobs" / job_id / "spec.md"
    spec_path.write_text("# Auto Spec\n- [ ] AC1: works", encoding="utf-8")

    # Point ClickUp to an unreachable local URL so sync fails; transition MUST still succeed!
    cfg_path = repo / "factory" / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["tracker"]["api_base_url"] = "http://127.0.0.1:1/api/v2"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    out = workflow_transition(repo, job_id, stage="spec-review")
    assert out["stage"] == "spec-review"

    engine = create_db_engine(db_url)
    with session_scope(engine) as session:
        links = session.execute(select(TrackerLink)).scalars().all()
        assert links == []


def test_tracker_api_endpoints_and_token_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, db_url = _setup_repo(tmp_path, monkeypatch)
    store = RepoBoardStore(repo, project_slug="hdxhome")
    store.create_job(
        {
            "id": "020-api-test",
            "title": "API tracker test",
            "branch": "factory/020-api-test",
            "worktree": ".worktrees/020-api-test",
            "stage": "spec-review",
            "round": 0,
            "idea": None,
            "checks": [],
        }
    )
    app = create_app(database_url=db_url, watch=False, csrf_token="test-csrf-token")
    with TestClient(app) as client:
        st_resp = client.get("/api/projects/hdxhome/tracker/status")
        assert st_resp.status_code == 200
        st = st_resp.json()
        assert st["provider"] == "clickup"
        assert st["enabled"] is True
        assert st["token_configured"] is True
        assert "pk_test_secret_token" not in st_resp.text

        # Link requires CSRF token
        no_csrf = client.post("/api/jobs/hdxhome/020-api-test/tracker/link", json={"external_id": "abc123"})
        assert no_csrf.status_code == 403

        linked = client.post(
            "/api/jobs/hdxhome/020-api-test/tracker/link",
            headers={"X-Factory-Token": "test-csrf-token"},
            json={"external_id": "abc123"},
        )
        assert linked.status_code == 200
        assert linked.json()["url"] == "https://app.clickup.com/t/abc123"

        detail = client.get("/api/jobs/hdxhome/020-api-test").json()
        assert detail["tracker"]["external_id"] == "abc123"
        assert detail["tracker_config"]["provider"] == "clickup"
        assert "pk_test_secret_token" not in json.dumps(detail)


def test_token_file_resolution_and_discover_lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, db_url = _setup_repo(tmp_path, monkeypatch)
    monkeypatch.delenv("CLICKUP_API_TOKEN", raising=False)

    env_file = repo / "backend" / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text('OTHER_KEY=foo\nCLICKUP_API_TOKEN="pk_test_secret_token"\n', encoding="utf-8")

    cfg_path = repo / "factory" / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["tracker"]["token_file"] = "backend/.env"
    cfg["tracker"]["workspace_id"] = "90182958697"
    cfg["tracker"]["list_id"] = ""
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    from factory_kit.tracker_sync import discover_project_tracker_lists

    fake = FakeClickUpServer()
    engine = create_db_engine(db_url)
    init_db(engine)
    with httpx.Client(transport=fake.transport()) as client:
        with session_scope(engine) as session:
            ingest_all(session)
            proj = session.execute(select(Project).where(Project.slug == "hdxhome")).scalar_one()
            disc = discover_project_tracker_lists(proj, http_client=client)
            assert disc["workspace_id"] == "90182958697"
            assert len(disc["lists"]) == 1
            assert disc["lists"][0]["list_id"] == "90123456"
            assert disc["lists"][0]["name"] == "HDXhome Sprint"
