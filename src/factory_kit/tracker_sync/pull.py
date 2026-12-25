"""Inbound ticket intake: parse ClickUp/Monday references and pull into factory jobs/backlog."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from factory_kit.adapters.tracker.base import TrackerError, strip_managed_block
from factory_kit.adapters.tracker.registry import build_tracker_adapter
from factory_kit.config import load_tracker_config
from factory_kit.db.models import Project
from factory_kit.ingest import atomic_write_text
from factory_kit.tracker_sync.links import link_entity_to_tracker

_CLICKUP_URL_RE = re.compile(r"https?://app\.clickup\.com/t/(?:(\d+)/)?([a-zA-Z0-9_-]+)/?")
_MONDAY_URL_RE = re.compile(r"https?://[^/]*monday\.com/boards/(\d+)(?:/views/\d+)?/pulses/(\d+)/?")


def parse_tracker_reference(raw: str, provider_hint: str | None = None) -> tuple[str | None, str, str | None]:
    """Parse a ClickUp/Monday task URL or bare ID into (provider, external_id, url)."""
    text_ref = (raw or "").strip()
    if not text_ref:
        raise ValueError("Ticket URL or ID is required")

    m_cu = _CLICKUP_URL_RE.search(text_ref)
    if m_cu:
        return "clickup", m_cu.group(2), text_ref

    m_mo = _MONDAY_URL_RE.search(text_ref)
    if m_mo:
        return "monday", m_mo.group(2), text_ref

    return (provider_hint.strip().lower() if provider_hint else None), text_ref, None


def _slugify_title(title: str, fallback: str) -> str:
    clean = re.sub(r"^\[[^\]]+\]\s*", "", title or "").strip()
    slug = re.sub(r"[^a-z0-9]+", "-", clean.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if len(slug) > 48:
        slug = slug[:48].rstrip("-")
    return slug or re.sub(r"[^a-z0-9-]+", "-", fallback.lower()).strip("-") or "ticket-job"


def pull_ticket_to_factory(
    session: Session,
    project: Project,
    ticket_ref: str,
    *,
    mode: str = "init-job",
    slug: str | None = None,
    dry_run: bool = False,
    token_override: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch a remote ClickUp/Monday ticket (0 LLM tokens) and initialize a job or backlog item."""
    if mode not in ("init-job", "backlog", "preview"):
        raise ValueError("mode must be 'init-job', 'backlog', or 'preview'")

    root = Path(project.root_path)
    cfg = load_tracker_config(root)
    configured_provider = str(cfg.get("provider") or "none")
    detected_provider, external_id, parsed_url = parse_tracker_reference(ticket_ref, provider_hint=configured_provider)

    eff_cfg = dict(cfg)
    if detected_provider and detected_provider != "none":
        eff_cfg["provider"] = detected_provider
    if eff_cfg["provider"] == "none":
        raise TrackerError(
            f"Project '{project.slug}' has no tracker configured; pass a full ClickUp/Monday URL or configure tracker.provider",
            status_code=400,
            code="tracker_not_configured",
        )

    adapter = build_tracker_adapter(
        eff_cfg,
        project_slug=project.slug,
        repo_root=root,
        token_override=token_override,
        http_client=http_client,
        require_list_id=False,
    )
    remote = adapter.get_task(external_id)
    if remote is None:
        raise TrackerError(
            f"Ticket '{external_id}' not found on {adapter.provider}",
            status_code=404,
            code="remote_task_not_found",
        )

    ticket_url = remote.url or parsed_url or adapter.task_url(remote.external_id)
    title = (remote.name or external_id).strip()
    pm_body = remote.pm_description.strip() if remote.pm_description else strip_managed_block(remote.markdown_description)

    feature_lines = [
        f"# {title}",
        "",
        f"- **Source ticket ({adapter.provider}):** {ticket_url or remote.external_id}",
        f"- **External ID:** `{remote.external_id}`",
    ]
    if remote.status:
        feature_lines.append(f"- **Remote status:** `{remote.status}`")
    if pm_body:
        feature_lines.extend(["", "## Ticket Context", "", pm_body])
    feature_md = "\n".join(feature_lines).strip() + "\n"

    suggested_slug = slug.strip() if slug and slug.strip() else _slugify_title(title, remote.external_id)
    out: dict[str, Any] = {
        "project": project.slug,
        "provider": adapter.provider,
        "external_id": remote.external_id,
        "url": ticket_url,
        "title": title,
        "status": remote.status,
        "suggested_slug": suggested_slug,
        "mode": "preview" if dry_run else mode,
        "feature_md": feature_md,
    }

    if dry_run or mode == "preview":
        return out

    if mode == "backlog":
        backlog_path = root / "factory" / "backlog.md"
        backlog_path.parent.mkdir(parents=True, exist_ok=True)
        existing_text = backlog_path.read_text(encoding="utf-8") if backlog_path.exists() else "# Factory backlog\n"
        ref_tag = f"(ticket: {adapter.provider}:{remote.external_id}" + (f" {ticket_url})" if ticket_url else ")")
        line = f"- [ ] {title} {ref_tag}"
        new_text = existing_text.rstrip() + "\n" + line + "\n"
        atomic_write_text(backlog_path, new_text)
        out["backlog_path"] = str(backlog_path)
        out["backlog_line"] = line
        return out

    from factory_kit.workflow import workflow_init_job

    created = workflow_init_job(
        root,
        slug=suggested_slug,
        title=title,
        feature=feature_md,
        sync_db=False,
    )
    job_id = str(created["id"])
    link_entity_to_tracker(
        session,
        project,
        entity_type="job",
        entity_key=job_id,
        external_id=remote.external_id,
        external_url=ticket_url,
        parent_external_id=remote.parent_id,
    )
    out["job"] = created
    out["job_id"] = job_id
    return out
