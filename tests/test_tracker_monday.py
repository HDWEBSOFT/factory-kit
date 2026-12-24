"""Tests for monday.com GraphQL API v2 adapter, HTML renderer, and ADR/spec sync."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from factory_kit.adapters.tracker.monday import markdown_to_monday_html
from factory_kit.config import register_project_in_config
from factory_kit.db.models import Project
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import RepoBoardStore, ingest_all
from factory_kit.tracker_sync import (
    discover_project_tracker_lists,
    inspect_project_tracker,
    link_entity_to_tracker,
    sync_project_tracker,
)


class FakeMondayServer:
    """In-memory monday.com GraphQL API v2 mock with main board + hidden subitems board."""

    def __init__(self) -> None:
        self.main_board_id = "200100"
        self.subitems_board_id = "200101"
        self.items: dict[str, dict[str, Any]] = {}
        self.updates: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._item_seq = 5000
        self._update_seq = 9000
        self.fail_edit_update = False

    def seed_pm_item(self, item_id: str, name: str, pm_update_html: str) -> None:
        self._update_seq += 1
        uid = str(self._update_seq)
        upd = {"id": uid, "body": pm_update_html, "text_body": pm_update_html}
        self.updates[uid] = upd
        self.items[item_id] = {
            "id": item_id,
            "name": name,
            "url": f"https://team.monday.com/boards/{self.main_board_id}/pulses/{item_id}",
            "board": {"id": self.main_board_id},
            "parent_item": None,
            "column_values": [{"id": "status", "type": "status", "text": "Backlog"}],
            "updates": [upd],
        }

    def _board_obj(self, board_id: str) -> dict[str, Any] | None:
        if board_id == self.main_board_id:
            return {
                "id": self.main_board_id,
                "name": "eWebinar Delivery",
                "board_kind": "public",
                "url": f"https://team.monday.com/boards/{self.main_board_id}",
                "workspace": {"id": "77", "name": "Engineering"},
                "groups": [{"id": "topics", "title": "Sprint"}, {"id": "backlog", "title": "Backlog"}],
                "columns": [
                    {
                        "id": "status",
                        "title": "Status",
                        "type": "status",
                        "settings_str": json.dumps(
                            {"labels": {"0": "Working on it", "1": "Done", "2": "In Review", "5": "Backlog"}}
                        ),
                    },
                    {
                        "id": "subitems",
                        "title": "Subitems",
                        "type": "subtasks",
                        "settings_str": json.dumps({"boardIds": [int(self.subitems_board_id)]}),
                    },
                ],
            }
        if board_id == self.subitems_board_id:
            return {
                "id": self.subitems_board_id,
                "name": "Subitems of eWebinar Delivery",
                "board_kind": "private",
                "url": f"https://team.monday.com/boards/{self.subitems_board_id}",
                "workspace": {"id": "77", "name": "Engineering"},
                "groups": [{"id": "subitems", "title": "Subitems"}],
                "columns": [
                    {
                        "id": "sub_status",
                        "title": "Status",
                        "type": "status",
                        "settings_str": json.dumps(
                            {"labels": {"0": "Working on it", "1": "Done", "2": "In Review", "5": "Backlog"}}
                        ),
                    }
                ],
            }
        return None

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.headers.get("Authorization") != "eyJ_monday_test_token":
                return httpx.Response(401, json={"errors": [{"message": "Not Authenticated"}]})
            if request.headers.get("API-Version") != "2024-10":
                return httpx.Response(400, json={"errors": [{"message": "Missing API-Version header"}]})

            payload = json.loads(request.content.decode("utf-8"))
            query = str(payload.get("query") or "")
            variables = payload.get("variables") or {}
            self.calls.append((query.strip().splitlines()[0], dict(variables)))

            if "boards(ids:" in query:
                ids = [str(x) for x in (variables.get("boardIds") or [])]
                boards = [b for bid in ids if (b := self._board_obj(bid)) is not None]
                return httpx.Response(200, json={"data": {"boards": boards}})

            if "boards(limit:" in query:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "boards": [
                                self._board_obj(self.main_board_id),
                                self._board_obj(self.subitems_board_id),
                            ]
                        }
                    },
                )

            if "items(ids:" in query:
                ids = [str(x) for x in (variables.get("ids") or [])]
                found = [self.items[i] for i in ids if i in self.items]
                return httpx.Response(200, json={"data": {"items": found}})

            if "create_item(" in query:
                self._item_seq += 1
                iid = str(self._item_seq)
                bid = str(variables["boardId"])
                cols = json.loads(variables["columnValues"]) if variables.get("columnValues") else {}
                status_label = (cols.get("status") or {}).get("label", "")
                item = {
                    "id": iid,
                    "name": variables["itemName"],
                    "url": f"https://team.monday.com/boards/{bid}/pulses/{iid}",
                    "board": {"id": bid},
                    "parent_item": None,
                    "group_id": variables.get("groupId"),
                    "column_values": [{"id": "status", "type": "status", "text": status_label}],
                    "updates": [],
                }
                self.items[iid] = item
                return httpx.Response(200, json={"data": {"create_item": item}})

            if "create_subitem(" in query:
                self._item_seq += 1
                iid = str(self._item_seq)
                parent_id = str(variables["parentItemId"])
                cols = json.loads(variables["columnValues"]) if variables.get("columnValues") else {}
                status_label = (cols.get("sub_status") or {}).get("label", "")
                item = {
                    "id": iid,
                    "name": variables["itemName"],
                    "url": f"https://team.monday.com/boards/{self.subitems_board_id}/pulses/{iid}",
                    "board": {"id": self.subitems_board_id},
                    "parent_item": {"id": parent_id},
                    "column_values": [{"id": "sub_status", "type": "status", "text": status_label}],
                    "updates": [],
                }
                self.items[iid] = item
                return httpx.Response(200, json={"data": {"create_subitem": item}})

            if "change_simple_column_value(" in query:
                iid = str(variables["itemId"])
                item = self.items[iid]
                item["name"] = variables["value"]
                return httpx.Response(200, json={"data": {"change_simple_column_value": {"id": iid, "name": item["name"]}}})

            if "change_column_value(" in query:
                iid = str(variables["itemId"])
                col_id = str(variables["columnId"])
                val = json.loads(variables["value"])
                item = self.items[iid]
                item["column_values"] = [{"id": col_id, "type": "status", "text": val.get("label", "")}]
                return httpx.Response(200, json={"data": {"change_column_value": {"id": iid}}})

            if "create_update(" in query:
                self._update_seq += 1
                uid = str(self._update_seq)
                iid = str(variables["itemId"])
                upd = {"id": uid, "body": variables["body"], "text_body": variables["body"]}
                self.updates[uid] = upd
                self.items[iid]["updates"].insert(0, upd)
                return httpx.Response(200, json={"data": {"create_update": {"id": uid}}})

            if "edit_update(" in query:
                if self.fail_edit_update:
                    return httpx.Response(200, json={"errors": [{"message": "edit_update not permitted"}]})
                uid = str(variables["updateId"])
                self.updates[uid]["body"] = variables["body"]
                return httpx.Response(200, json={"data": {"edit_update": {"id": uid}}})

            return httpx.Response(400, json={"errors": [{"message": f"Unhandled GraphQL query: {query[:80]}"}]})

        return httpx.MockTransport(handler)


def _setup_monday_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    home = tmp_path / "factory-home"
    monkeypatch.setenv("FACTORY_KIT_HOME", str(home))
    monkeypatch.setenv("MONDAY_API_TOKEN", "eyJ_monday_test_token")

    repo = tmp_path / "ewebinar"
    (repo / "factory" / "ideas").mkdir(parents=True)
    (repo / "docs" / "adr").mkdir(parents=True)

    cfg = {
        "project": {"slug": "ewebinar", "name": "eWebinar", "stack": "generic", "forge": "github"},
        "policy": {"base_branch": "origin/main", "adr_dir": "docs/adr"},
        "tracker": {
            "provider": "monday",
            "enabled": True,
            "board_id": "200100",
            "group_id": "topics",
            "sync_mode": "auto",
            "sync_on": ["spec-review", "pr-open", "merged"],
            "collapse_single_slice": True,
            "stage_map": {
                "spec": "Backlog",
                "spec-review": "In Review",
                "build": "Working on it",
                "pr-open": "In Review",
                "merged": "Done",
            },
        },
    }
    (repo / "factory" / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    register_project_in_config(
        {
            "slug": "ewebinar",
            "name": "eWebinar",
            "root_path": str(repo),
            "stack": "generic",
            "forge": "github",
            "base_branch": "origin/main",
        }
    )
    return repo, f"sqlite:///{home / 'factory.db'}"


def test_markdown_to_monday_html_renders_tables_checklists_code_and_escapes_html() -> None:
    md = (
        "## Factory Kit Sync\n\n"
        "- **Project:** `ewebinar`\n"
        "- [x] **AC1**: Handle `<script>` safely\n"
        "- [ ] **AC2**: See [PR #42](https://github.com/org/repo/pull/42)\n\n"
        "| Slice | Stage |\n"
        "| --- | --- |\n"
        "| 1/2 | `merged` |\n\n"
        "```python\nx = 1 < 2\n```\n"
    )
    rendered = markdown_to_monday_html(md)
    assert "<h2>Factory Kit Sync</h2>" in rendered
    assert "<code>ewebinar</code>" in rendered
    assert "☑" in rendered
    assert "&lt;script&gt;" in rendered
    assert '<a href="https://github.com/org/repo/pull/42" target="_blank">PR #42</a>' in rendered
    assert "<table><thead><tr><th>Slice</th><th>Stage</th></tr></thead>" in rendered
    assert "<pre><code>x = 1 &lt; 2</code></pre>" in rendered


def test_monday_discover_inspect_and_sync_adr_subitems_and_collapsed_single(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db_url = _setup_monday_repo(tmp_path, monkeypatch)

    (repo / "docs" / "adr" / "0005-chat-export.md").write_text(
        "# ADR-0005: Async Chat Export\n\n## Decision\nStream exports to S3.\n",
        encoding="utf-8",
    )
    (repo / "factory" / "ideas" / "quick-banner.adr.md").write_text(
        "# Quick Banner\n\n## Decision\nSingle banner component.\n",
        encoding="utf-8",
    )

    store = RepoBoardStore(repo, project_slug="ewebinar")
    store.create_job(
        {
            "id": "001-export-api",
            "title": "Add export endpoint",
            "branch": "factory/001-export-api",
            "worktree": ".worktrees/001-export-api",
            "stage": "merged",
            "round": 1,
            "idea": {"slug": "chat-export", "n": 1, "m": 2},
            "checks": [],
        }
    )
    store.create_job(
        {
            "id": "002-export-ui",
            "title": "Add export button",
            "branch": "factory/002-export-ui",
            "worktree": ".worktrees/002-export-ui",
            "stage": "build",
            "round": 1,
            "idea": {"slug": "chat-export", "n": 2, "m": 2},
            "checks": [],
        }
    )
    store.create_job(
        {
            "id": "003-quick-banner",
            "title": "Render quick banner",
            "branch": "factory/003-quick-banner",
            "worktree": ".worktrees/003-quick-banner",
            "stage": "spec-review",
            "round": 0,
            "idea": {"slug": "quick-banner", "n": 1, "m": 1},
            "checks": [],
        }
    )

    for jid, spec in [
        ("001-export-api", "# Spec 001\n- [ ] AC1: POST /exports"),
        ("002-export-ui", "# Spec 002\n- [ ] AC1: Download button"),
        ("003-quick-banner", "# Spec 003\n- [ ] AC1: Banner visible"),
    ]:
        p = repo / "factory" / "jobs" / jid / "spec.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(spec, encoding="utf-8")

    fake = FakeMondayServer()
    engine = create_db_engine(db_url)
    init_db(engine)

    with httpx.Client(transport=fake.transport()) as client:
        with session_scope(engine) as session:
            ingest_all(session)
            proj = session.execute(select(Project).where(Project.slug == "ewebinar")).scalar_one()

            # Discover skips "Subitems of ..." boards
            disc = discover_project_tracker_lists(proj, http_client=client)
            assert len(disc["boards"]) == 1
            assert disc["boards"][0]["board_id"] == "200100"
            assert "In Review" in disc["boards"][0]["statuses"]

            # Inspect discovers both main board + hidden subitems board status column
            info = inspect_project_tracker(proj, http_client=client)
            assert info["name"] == "eWebinar Delivery"
            assert info["extra"]["status_column_id"] == "status"
            assert info["extra"]["subitem_status_column_id"] == "sub_status"

            # Sync creates 1 parent ADR item + 2 subitems + 1 collapsed 1/1 item
            res = sync_project_tracker(session, proj, http_client=client)
            assert res["error_count"] == 0
            assert res["synced_count"] == 4
            assert len(fake.items) == 4

            by_key = {(r["entity_type"], r["entity_key"]): r for r in res["items"]}
            adr_id = by_key[("adr", "chat-export")]["external_id"]
            sub1_id = by_key[("job", "001-export-api")]["external_id"]
            sub2_id = by_key[("job", "002-export-ui")]["external_id"]
            single_id = by_key[("job", "003-quick-banner")]["external_id"]

            assert fake.items[adr_id]["parent_item"] is None
            assert fake.items[adr_id]["group_id"] == "topics"
            assert "Stream exports to S3." in fake.items[adr_id]["updates"][0]["body"]

            assert fake.items[sub1_id]["parent_item"] == {"id": adr_id}
            assert fake.items[sub1_id]["column_values"][0]["text"] == "Done"
            assert fake.items[sub2_id]["parent_item"] == {"id": adr_id}
            assert fake.items[sub2_id]["column_values"][0]["text"] == "Working on it"
            assert "Download button" in fake.items[sub2_id]["updates"][0]["body"]

            # Collapsed 1/1 item has BOTH ADR and Spec in its managed update
            assert fake.items[single_id]["parent_item"] is None
            single_html = fake.items[single_id]["updates"][0]["body"]
            assert "Single banner component." in single_html
            assert "Banner visible" in single_html

            # Second sync is zero-write idempotent
            calls_before = len(fake.calls)
            res2 = sync_project_tracker(session, proj, http_client=client)
            assert res2["synced_count"] == 0
            assert res2["unchanged_count"] == 4
            assert len(fake.calls) == calls_before


def test_monday_link_existing_pm_item_preserves_pm_update_and_edits_managed_update_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db_url = _setup_monday_repo(tmp_path, monkeypatch)
    store = RepoBoardStore(repo, project_slug="ewebinar")
    store.create_job(
        {
            "id": "010-existing",
            "title": "Fix webinar replay",
            "branch": "factory/010-existing",
            "worktree": ".worktrees/010-existing",
            "stage": "spec-review",
            "round": 0,
            "idea": None,
            "checks": [],
        }
    )
    spec_path = repo / "factory" / "jobs" / "010-existing" / "spec.md"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text("# Spec v1\n- [ ] AC1: Seek works", encoding="utf-8")

    fake = FakeMondayServer()
    fake.seed_pm_item("7777", "PM Replay Issue", "<p>VIP customer reported seek jump.</p>")

    engine = create_db_engine(db_url)
    init_db(engine)

    with httpx.Client(transport=fake.transport()) as client:
        with session_scope(engine) as session:
            ingest_all(session)
            proj = session.execute(select(Project).where(Project.slug == "ewebinar")).scalar_one()

            link_entity_to_tracker(
                session,
                proj,
                entity_type="job",
                entity_key="010-existing",
                external_id="7777",
            )
            res1 = sync_project_tracker(session, proj, job_id="010-existing", http_client=client)
            assert res1["synced_count"] == 1
            # PM title preserved + PM update preserved + 1 managed update added
            assert fake.items["7777"]["name"] == "PM Replay Issue"
            assert len(fake.items["7777"]["updates"]) == 2
            assert any("VIP customer reported seek jump." in u["body"] for u in fake.items["7777"]["updates"])
            assert any("Seek works" in u["body"] for u in fake.items["7777"]["updates"])

            # Edit spec and sync again -> edits managed update IN PLACE (still 2 updates total, no spam!)
            spec_path.write_text("# Spec v2\n- [ ] AC1: Seek and scrub work", encoding="utf-8")
            res2 = sync_project_tracker(session, proj, job_id="010-existing", http_client=client)
            assert res2["synced_count"] == 1
            assert len(fake.items["7777"]["updates"]) == 2
            assert any("Seek and scrub work" in u["body"] for u in fake.items["7777"]["updates"])
            assert not any("Seek works" in u["body"] for u in fake.items["7777"]["updates"])
