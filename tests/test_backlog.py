"""Tests for backlog.md / ideas/*.adr.md parser and Backlog API endpoints."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_tracker_clickup import _setup_repo

from factory_kit.backlog import parse_project_backlog, read_idea_document
from factory_kit.ingest import RepoBoardStore
from factory_kit.server import create_app


def test_parse_project_backlog_slices_dependencies_evidence_and_tickets(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "factory" / "ideas").mkdir(parents=True)
    (repo / "factory" / "ideas" / "admin-outbox.adr.md").write_text(
        "# ADR-01: Admin Outbox\n\n**Status:** Accepted\n\nDetails here.\n",
        encoding="utf-8",
    )
    (repo / "factory" / "backlog.md").write_text(
        "\n".join(
            [
                "# Factory backlog",
                "",
                "```markdown",
                "- [ ] [example-in-fence 1/2] Should be ignored (adr: ideas/example.adr.md)",
                "```",
                "- [ ] [<slug> 2/4] <text> (adr: ideas/<slug>.adr.md)",
                "",
                "- [x] [admin-outbox 1/3] Outbox schema migration (adr: ideas/admin-outbox.adr.md) → 001-outbox-schema",
                "- [ ] [admin-outbox 2/3] Outbox read API (adr: ideas/admin-outbox.adr.md)",
                "- [ ] [admin-outbox 3/3] Outbox frontend UI (adr: ideas/admin-outbox.adr.md)",
                "- [ ] Backend, after 002-media-fix is merged: hide parameters (evidence: jobs/002-media-fix/round-1/review-principal.md, factory/events.jsonl)",
                "- [ ] Pull request from PM (ticket: clickup:cu_42 https://app.clickup.com/t/cu_42)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    parsed = parse_project_backlog(
        project_slug="hdxpay",
        project_name="HDXPay",
        project_root=repo,
        job_stages={
            "001-outbox-schema": "merged",
            "002-media-fix": "pr-open",
        },
    )

    assert parsed["open_count"] == 4
    assert parsed["done_count"] == 1
    assert parsed["ready_count"] == 2
    assert parsed["blocked_count"] == 2

    items = parsed["items"]
    assert len(items) == 5

    # Item 0: done slice 1/3
    assert items[0]["status"] == "done"
    assert items[0]["idea_slug"] == "admin-outbox"
    assert items[0]["slice_n"] == 1
    assert items[0]["slice_m"] == 3
    assert items[0]["job_id"] == "001-outbox-schema"
    assert items[0]["job_stage"] == "merged"
    assert items[0]["adr_path"] == "ideas/admin-outbox.adr.md"
    assert items[0]["adr_exists"] is True

    # Item 1: slice 2/3 -> ready & marked NEXT because slice 1/3 is merged
    assert items[1]["status"] == "next"
    assert items[1]["is_next"] is True
    assert items[1]["blockers"] == []

    # Item 2: slice 3/3 -> blocked because slice 2/3 is still open
    assert items[2]["status"] == "blocked"
    assert items[2]["blockers"][0]["type"] == "slice"
    assert items[2]["blockers"][0]["slice_n"] == 2

    # Item 3: explicit "after 002-media-fix is merged" -> blocked because 002 is pr-open
    assert items[3]["status"] == "blocked"
    assert items[3]["blockers"][0]["type"] == "job"
    assert items[3]["blockers"][0]["job_id"] == "002-media-fix"
    assert items[3]["blockers"][0]["stage"] == "pr-open"
    assert len(items[3]["evidence"]) == 2
    assert items[3]["evidence"][0] == {
        "label": "jobs/002-media-fix/round-1/review-principal.md",
        "job_id": "002-media-fix",
        "artifact": "round-1/review-principal.md",
    }
    assert items[3]["evidence"][1]["job_id"] is None

    # Item 4: ticket ref -> ready
    assert items[4]["status"] == "ready"
    assert items[4]["ticket"] == {
        "provider": "clickup",
        "external_id": "cu_42",
        "url": "https://app.clickup.com/t/cu_42",
    }

    # Ideas summary
    assert len(parsed["ideas"]) == 1
    idea = parsed["ideas"][0]
    assert idea["slug"] == "admin-outbox"
    assert idea["title"] == "ADR-01: Admin Outbox"
    assert idea["adr_status"] == "Accepted"
    assert idea["done_count"] == 1
    assert idea["merged_count"] == 1
    assert idea["open_count"] == 2
    assert idea["total_count"] == 3

    # Safe ADR read & traversal guard
    doc = read_idea_document(repo, "ideas/admin-outbox.adr.md")
    assert doc is not None
    assert "Details here." in doc["content"]
    assert read_idea_document(repo, "../backlog.md") is None
    assert read_idea_document(repo, "backlog.md") is None


def test_backlog_and_idea_api_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, db_url = _setup_repo(tmp_path, monkeypatch)
    (repo / "factory" / "ideas").mkdir(parents=True, exist_ok=True)
    (repo / "factory" / "ideas" / "lead-transfer.adr.md").write_text(
        "# Lead Transfer ADR\n\nStatus: Accepted\n\nArchitecture notes.\n",
        encoding="utf-8",
    )
    (repo / "factory" / "backlog.md").write_text(
        "\n".join(
            [
                "# Factory backlog",
                "- [x] [lead-transfer 1/2] Schema (adr: ideas/lead-transfer.adr.md) → 001-lead-schema",
                "- [ ] [lead-transfer 2/2] UI (adr: ideas/lead-transfer.adr.md)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    store = RepoBoardStore(repo, project_slug="hdxhome")
    store.create_job(
        {
            "id": "001-lead-schema",
            "title": "Lead schema",
            "branch": "factory/001-lead-schema",
            "worktree": ".worktrees/001-lead-schema",
            "stage": "pr-open",
            "round": 1,
            "idea": {"slug": "lead-transfer", "n": 1, "m": 2},
            "checks": [],
        }
    )

    sent: list[tuple[str, str, bool]] = []

    def fake_send_prompt(pane_id: str, text: str, *, force: bool = False):
        sent.append((pane_id, text, force))
        return {"ok": True, "pane_id": pane_id, "status_before": "idle"}

    monkeypatch.setattr("factory_kit.server.send_prompt", fake_send_prompt)

    app = create_app(database_url=db_url, watch=False, csrf_token="tok-backlog")
    with TestClient(app) as client:
        res = client.get("/api/backlog")
        assert res.status_code == 200
        body = res.json()
        assert body["counts"]["open"] == 1
        assert body["counts"]["done"] == 1
        assert body["counts"]["blocked"] == 1
        assert len(body["ideas"]) == 1

        # Slice 2/2 is blocked because slice 1/2 (001-lead-schema) is pr-open, not merged
        open_items = client.get("/api/backlog", params={"status": "open"}).json()["items"]
        assert len(open_items) == 1
        assert open_items[0]["status"] == "blocked"
        assert open_items[0]["blockers"][0]["job_id"] == "001-lead-schema"

        # Exclude filter
        excluded = client.get("/api/backlog", params={"exclude": "hdxhome"}).json()
        assert excluded["counts"]["total"] == 0

        # ADR preview endpoint
        adr_ok = client.get("/api/projects/hdxhome/ideas/ideas/lead-transfer.adr.md")
        assert adr_ok.status_code == 200
        assert "Architecture notes." in adr_ok.json()["content"]

        # Non-ideas path rejected with 403
        adr_forbidden = client.get("/api/projects/hdxhome/ideas/backlog.md")
        assert adr_forbidden.status_code == 403

        # Missing ADR returns 404
        adr_missing = client.get("/api/projects/hdxhome/ideas/ideas/nonexistent.adr.md")
        assert adr_missing.status_code == 404

        # Project-level Herdr prompt requires CSRF token
        unauth = client.post(
            "/api/projects/hdxhome/agent/prompt",
            json={"pane_id": "pane-1", "text": "/factory next"},
        )
        assert unauth.status_code == 403

        ok = client.post(
            "/api/projects/hdxhome/agent/prompt",
            headers={"X-Factory-Token": "tok-backlog"},
            json={"pane_id": "pane-1", "text": "/factory next"},
        )
        assert ok.status_code == 200
        assert ok.json()["ok"] is True
        assert sent == [("pane-1", "/factory next", False)]
