"""Tracker sync engine mapping ADRs to parent tasks and slice specs to subtasks."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from factory_kit.adapters.tracker.base import (
    TrackerAdapter,
    TrackerError,
    TrackerTaskPayload,
    merge_managed_block,
    render_managed_block,
    strip_managed_block,
)
from factory_kit.adapters.tracker.registry import build_tracker_adapter
from factory_kit.config import (
    detect_project,
    load_repo_config,
    load_repo_policy,
    load_tracker_config,
    resolve_tracker_token,
    utc_now_iso,
)
from factory_kit.db.models import Job, JobArtifact, Project, TrackerLink
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import RepoBoardStore, atomic_write_text, ingest_project, sync_projects_from_config

_PUBLISHED_COMMENT_RE = re.compile(r"<!--\s*published\s+as\s+([^\s]+)\s+in\s+", re.IGNORECASE)
_ADR_NUM_RE = re.compile(r"^(\d{3,4})-")
_HEADING_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_ADR_TITLE_PREFIX_RE = re.compile(r"^ADR[-\s]?\d+\s*[:—-]\s*", re.IGNORECASE)


@dataclass(slots=True)
class ResolvedAdr:
    slug: str
    number: str | None
    title: str
    rel_path: str
    content: str
    is_draft: bool

    @property
    def label(self) -> str:
        return f"ADR-{self.number}" if self.number else "ADR"


def _clean_adr_title(raw_title: str, slug: str) -> str:
    cleaned = _ADR_TITLE_PREFIX_RE.sub("", raw_title.strip()).strip()
    return cleaned or slug.replace("-", " ").title()


def _extract_heading(content: str, fallback: str) -> str:
    m = _HEADING_RE.search(content)
    if m:
        return m.group(1).strip()
    return fallback


def resolve_adr_for_idea(root: Path, policy: dict[str, Any], idea_slug: str) -> ResolvedAdr | None:
    """Locate the published ADR in policy.adr_dir or fallback to factory/ideas/<slug>.adr.md."""
    slug = idea_slug.strip()
    if not slug:
        return None

    adr_dir_rel = str(policy.get("adr_dir") or "docs/adr").strip("/")
    adr_dir = (root / adr_dir_rel).resolve()
    draft_path = (root / "factory" / "ideas" / f"{slug}.adr.md").resolve()

    published_path: Path | None = None
    if draft_path.exists() and draft_path.is_file():
        draft_head = draft_path.read_text(encoding="utf-8", errors="replace")[:500]
        m_pub = _PUBLISHED_COMMENT_RE.search(draft_head)
        if m_pub:
            candidate = (root / m_pub.group(1).strip()).resolve()
            if candidate.exists() and candidate.is_file() and candidate.is_relative_to(root.resolve()):
                published_path = candidate

    if published_path is None and adr_dir.exists() and adr_dir.is_dir():
        matches = sorted(adr_dir.glob(f"*-{slug}.md"))
        if matches:
            published_path = matches[0].resolve()
        else:
            exact = (adr_dir / f"{slug}.md").resolve()
            if exact.exists() and exact.is_file():
                published_path = exact

    if published_path is not None and published_path.exists():
        content = published_path.read_text(encoding="utf-8", errors="replace").strip()
        m_num = _ADR_NUM_RE.match(published_path.name)
        num = m_num.group(1) if m_num else None
        raw_title = _extract_heading(content, slug.replace("-", " ").title())
        return ResolvedAdr(
            slug=slug,
            number=num,
            title=_clean_adr_title(raw_title, slug),
            rel_path=published_path.relative_to(root.resolve()).as_posix(),
            content=content,
            is_draft=False,
        )

    if draft_path.exists() and draft_path.is_file():
        content = draft_path.read_text(encoding="utf-8", errors="replace").strip()
        raw_title = _extract_heading(content, slug.replace("-", " ").title())
        return ResolvedAdr(
            slug=slug,
            number=None,
            title=_clean_adr_title(raw_title, slug),
            rel_path=draft_path.relative_to(root.resolve()).as_posix(),
            content=content,
            is_draft=True,
        )

    return None


def resolve_spec_for_job(session: Session | None, root: Path, job_row: Job | None, job_key: str) -> str | None:
    """Read spec.md from disk first, falling back to persisted DB artifact snapshot."""
    spec_path = (root / "factory" / "jobs" / job_key / "spec.md").resolve()
    if spec_path.exists() and spec_path.is_file():
        return spec_path.read_text(encoding="utf-8", errors="replace").strip()
    if session is not None and job_row is not None:
        art = session.execute(
            select(JobArtifact).where(JobArtifact.job_id == job_row.id, JobArtifact.rel_path == "spec.md")
        ).scalar_one_or_none()
        if art is not None and art.content.strip():
            return art.content.strip()
    return None


def _job_prefix(job_key: str) -> str:
    prefix = job_key.split("-", 1)[0]
    return prefix if prefix.isdigit() else job_key


def _format_checks_md(checks: list[dict[str, Any]]) -> str:
    if not checks:
        return ""
    lines = ["### Verification Checks", ""]
    for c in checks:
        st = str(c.get("status") or "open").lower()
        mark = "x" if st == "verified" else " "
        ac = str(c.get("ac") or "").strip()
        text = str(c.get("text") or "").strip()
        suffix = f" _(failed: {c.get('note') or 'needs fix'})_" if st == "failed" else ""
        lines.append(f"- [{mark}] **{ac}**: {text}{suffix}")
    return "\n".join(lines)


def _derive_adr_stage(sibling_jobs: list[dict[str, Any]], expected_total: int) -> str:
    if not sibling_jobs:
        return "spec"
    stages = [str(j.get("stage") or "spec") for j in sibling_jobs]
    merged_count = sum(1 for s in stages if s == "merged")
    if merged_count >= max(expected_total, len(stages)):
        return "merged"
    if any(s in ("needs-human", "failed") for s in stages):
        return "needs-human"
    if any(s in ("pr-open", "approve") for s in stages):
        return "pr-open"
    if any(s in ("build", "review") for s in stages):
        return "build"
    if any(s == "spec-review" for s in stages):
        return "spec-review"
    return "spec"


def _map_status(stage: str, stage_map: dict[str, Any], fallback_map: dict[str, Any] | None = None) -> str | None:
    if stage in stage_map and str(stage_map[stage] or "").strip():
        return str(stage_map[stage]).strip()
    if fallback_map and stage in fallback_map and str(fallback_map[stage] or "").strip():
        return str(fallback_map[stage]).strip()
    return None


def _render_adr_parent_body(
    *,
    project_slug: str,
    adr: ResolvedAdr,
    sibling_jobs: list[dict[str, Any]],
    expected_total: int,
    include_html_comments: bool = True,
) -> str:
    merged_cnt = sum(1 for j in sibling_jobs if j.get("stage") == "merged")
    total_cnt = max(expected_total, len(sibling_jobs))
    meta_lines = [
        f"- **Project:** `{project_slug}`",
        f"- **Idea:** `{adr.slug}`",
        f"- **ADR file:** `{adr.rel_path}` ({'draft' if adr.is_draft else 'published'})",
        f"- **Slice progress:** {merged_cnt}/{total_cnt} merged",
    ]
    sections: list[str] = ["\n".join(meta_lines)]

    if sibling_jobs:
        ordered = sorted(
            sibling_jobs,
            key=lambda j: (int((j.get("idea") or {}).get("n") or 0), str(j.get("id") or "")),
        )
        rows = ["### Slices", "", "| Slice | Job | Stage | PR |", "| --- | --- | --- | --- |"]
        for j in ordered:
            idea = j.get("idea") if isinstance(j.get("idea"), dict) else {}
            n = idea.get("n") or "?"
            m = idea.get("m") or total_cnt
            jid = str(j.get("id") or "")
            stage = str(j.get("stage") or "spec")
            pr = str(j.get("pr") or "")
            pr_col = f"[PR]({pr})" if pr else "—"
            rows.append(f"| {n}/{m} | `{jid}` — {j.get('title') or jid} | `{stage}` | {pr_col} |")
        sections.append("\n".join(rows))

    sections.append(f"### Architecture Decision Record\n\n{adr.content}")
    return render_managed_block("\n\n".join(sections), include_html_comments=include_html_comments)


def _render_job_body(
    *,
    project_slug: str,
    job: dict[str, Any],
    spec_md: str | None,
    adr: ResolvedAdr | None,
    include_adr_inline: bool,
    include_spec: bool,
    include_html_comments: bool = True,
) -> str:
    job_id = str(job.get("id") or "")
    stage = str(job.get("stage") or "spec")
    rnd = int(job.get("round") or 0)
    branch = str(job.get("branch") or "")
    pr_url = str(job.get("pr") or "")
    verify = job.get("verify") if isinstance(job.get("verify"), dict) else {}
    verify_status = str(verify.get("status") or "—")
    checks = job.get("checks") if isinstance(job.get("checks"), list) else []
    open_checks = sum(1 for c in checks if isinstance(c, dict) and c.get("status") in ("open", "failed"))

    meta_lines = [
        f"- **Project:** `{project_slug}`",
        f"- **Job:** `{job_id}`",
        f"- **Stage:** `{stage}` (round {rnd})",
    ]
    if branch:
        meta_lines.append(f"- **Branch:** `{branch}`")
    if pr_url:
        draft_note = " (draft)" if job.get("draft_pr") else ""
        meta_lines.append(f"- **Pull Request:** {pr_url}{draft_note}")
    if verify_status != "—":
        meta_lines.append(f"- **Verify:** `{verify_status}`")
    if checks:
        meta_lines.append(f"- **Checks:** {len(checks) - open_checks}/{len(checks)} verified")
    idea = job.get("idea") if isinstance(job.get("idea"), dict) else None
    if idea and idea.get("slug"):
        meta_lines.append(f"- **Idea slice:** `{idea['slug']}` ({idea.get('n', 1)}/{idea.get('m', 1)})")
    if adr is not None:
        meta_lines.append(f"- **ADR:** `{adr.rel_path}` ({adr.label})")

    sections: list[str] = ["\n".join(meta_lines)]

    checks_md = _format_checks_md([c for c in checks if isinstance(c, dict)])
    if checks_md:
        sections.append(checks_md)

    if include_adr_inline and adr is not None:
        sections.append(f"### Architecture Decision Record\n\n{adr.content}")

    if include_spec and spec_md:
        sections.append(f"### Specification\n\n{spec_md}")

    return render_managed_block("\n\n".join(sections), include_html_comments=include_html_comments)


def _payload_sha(
    *,
    name: str,
    status: str | None,
    parent_id: str | None,
    managed_block: str,
    tags: list[str],
) -> str:
    canonical = json.dumps(
        {
            "name": name,
            "status": status or "",
            "parent_id": parent_id or "",
            "managed_block": managed_block,
            "tags": sorted(str(t) for t in tags),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _looks_like_factory_title(name: str) -> bool:
    stripped = (name or "").strip()
    return stripped.startswith("[")


def _load_repo_links_file(root: Path) -> dict[str, Any]:
    path = root / "factory" / "tracker-links.json"
    if not path.exists():
        return {"adrs": {}, "jobs": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("adrs", {})
            data.setdefault("jobs", {})
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"adrs": {}, "jobs": {}}


def _save_repo_link(
    root: Path,
    *,
    entity_type: str,
    entity_key: str,
    provider: str,
    external_id: str,
    url: str | None,
    parent_external_id: str | None,
    synced_at: str | None,
) -> None:
    data = _load_repo_links_file(root)
    bucket_key = "adrs" if entity_type == "adr" else "jobs"
    bucket = data.setdefault(bucket_key, {})
    bucket[entity_key] = {
        "provider": provider,
        "external_id": external_id,
        "url": url,
        "parent_external_id": parent_external_id,
        "last_synced_at": synced_at,
    }
    atomic_write_text(root / "factory" / "tracker-links.json", json.dumps(data, indent=2, sort_keys=True) + "\n")


def _write_job_tracker_to_board(
    store: RepoBoardStore,
    job_key: str,
    *,
    provider: str,
    external_id: str,
    url: str | None,
    parent_external_id: str | None,
    synced_at: str | None,
) -> None:
    tracker_meta = {
        "provider": provider,
        "external_id": external_id,
        "url": url,
        "parent_external_id": parent_external_id,
        "last_synced_at": synced_at,
    }

    def mut(job: dict[str, Any]) -> dict[str, Any]:
        job["tracker"] = tracker_meta
        return job

    store.update_job(job_key, mut)


def _get_or_init_link(
    session: Session,
    *,
    project_id: int,
    entity_type: str,
    entity_key: str,
    provider: str,
) -> TrackerLink | None:
    return session.execute(
        select(TrackerLink).where(
            TrackerLink.project_id == project_id,
            TrackerLink.entity_type == entity_type,
            TrackerLink.entity_key == entity_key,
            TrackerLink.provider == provider,
        )
    ).scalar_one_or_none()


def _upsert_link_row(
    session: Session,
    *,
    project_id: int,
    entity_type: str,
    entity_key: str,
    provider: str,
    external_id: str,
    external_url: str | None,
    parent_external_id: str | None,
    last_synced_sha: str | None,
    last_synced_at: str | None,
    last_error: str | None,
    now: str,
) -> TrackerLink:
    row = _get_or_init_link(
        session,
        project_id=project_id,
        entity_type=entity_type,
        entity_key=entity_key,
        provider=provider,
    )
    if row is None:
        row = TrackerLink(
            project_id=project_id,
            entity_type=entity_type,
            entity_key=entity_key,
            provider=provider,
            external_id=external_id,
            external_url=external_url,
            parent_external_id=parent_external_id,
            last_synced_sha=last_synced_sha,
            last_synced_at=last_synced_at,
            last_error=last_error,
            updated_at=now,
        )
        session.add(row)
    else:
        row.external_id = external_id
        if external_url is not None:
            row.external_url = external_url
        row.parent_external_id = parent_external_id
        if last_synced_sha is not None:
            row.last_synced_sha = last_synced_sha
        if last_synced_at is not None:
            row.last_synced_at = last_synced_at
        row.last_error = last_error
        row.updated_at = now
    session.flush()
    return row


def _sync_single_entity(
    session: Session,
    *,
    project: Project,
    root: Path,
    store: RepoBoardStore,
    adapter: TrackerAdapter | None,
    provider: str,
    entity_type: str,
    entity_key: str,
    name: str,
    status: str | None,
    parent_id: str | None,
    managed_block: str,
    tags: list[str],
    dry_run: bool,
    force: bool,
    recreate: bool,
) -> dict[str, Any]:
    now = utc_now_iso()
    existing = _get_or_init_link(
        session,
        project_id=project.id,
        entity_type=entity_type,
        entity_key=entity_key,
        provider=provider,
    )
    sha = _payload_sha(name=name, status=status, parent_id=parent_id, managed_block=managed_block, tags=tags)

    if existing is not None and existing.external_id and existing.last_synced_sha == sha and not force:
        return {
            "entity_type": entity_type,
            "entity_key": entity_key,
            "action": "unchanged",
            "external_id": existing.external_id,
            "url": existing.external_url,
            "parent_external_id": existing.parent_external_id,
            "name": name,
            "status": status,
        }

    if dry_run:
        return {
            "entity_type": entity_type,
            "entity_key": entity_key,
            "action": "would_update" if (existing is not None and existing.external_id) else "would_create",
            "external_id": existing.external_id if existing is not None else None,
            "url": existing.external_url if existing is not None else None,
            "parent_external_id": parent_id,
            "name": name,
            "status": status,
        }

    if adapter is None:
        raise TrackerError("Tracker adapter is not initialized", status_code=500, code="adapter_missing")

    try:
        if existing is not None and existing.external_id:
            remote = adapter.get_task(existing.external_id)
            if remote is None:
                if not recreate:
                    raise TrackerError(
                        f"Linked {provider} task '{existing.external_id}' not found remotely (pass --recreate to create a new task)",
                        status_code=404,
                        code="remote_task_not_found",
                    )
                task = adapter.create_task(
                    TrackerTaskPayload(
                        name=name,
                        markdown_description=managed_block + "\n",
                        status=status,
                        parent_id=parent_id,
                        tags=tags,
                    )
                )
                action = "recreated"
            else:
                merged_md = (
                    managed_block + "\n"
                    if adapter.uses_managed_updates
                    else merge_managed_block(remote.markdown_description, managed_block)
                )
                # Preserve custom PM-authored title if the remote task was manually linked
                effective_name = name
                if remote.name.strip() and not _looks_like_factory_title(remote.name) and existing.last_synced_sha is None:
                    effective_name = remote.name
                task = adapter.update_task(
                    existing.external_id,
                    TrackerTaskPayload(
                        name=effective_name,
                        markdown_description=merged_md,
                        status=status,
                        parent_id=parent_id,
                        tags=tags,
                    ),
                )
                action = "updated"
        else:
            task = adapter.create_task(
                TrackerTaskPayload(
                    name=name,
                    markdown_description=managed_block + "\n",
                    status=status,
                    parent_id=parent_id,
                    tags=tags,
                )
            )
            action = "created"
    except TrackerError as exc:
        if existing is not None:
            existing.last_error = str(exc)
            existing.updated_at = now
            session.flush()
        raise

    task_url = task.url or adapter.task_url(task.external_id)
    _upsert_link_row(
        session,
        project_id=project.id,
        entity_type=entity_type,
        entity_key=entity_key,
        provider=provider,
        external_id=task.external_id,
        external_url=task_url,
        parent_external_id=parent_id or task.parent_id,
        last_synced_sha=sha,
        last_synced_at=now,
        last_error=None,
        now=now,
    )
    _save_repo_link(
        root,
        entity_type=entity_type,
        entity_key=entity_key,
        provider=provider,
        external_id=task.external_id,
        url=task_url,
        parent_external_id=parent_id or task.parent_id,
        synced_at=now,
    )
    if entity_type == "job":
        _write_job_tracker_to_board(
            store,
            entity_key,
            provider=provider,
            external_id=task.external_id,
            url=task_url,
            parent_external_id=parent_id or task.parent_id,
            synced_at=now,
        )
        store.emit_event(
            entity_key,
            "tracker.synced",
            {
                "provider": provider,
                "action": action,
                "external_id": task.external_id,
                "parent_external_id": parent_id or task.parent_id,
                "url": task_url,
            },
            runtime="tracker",
        )

    return {
        "entity_type": entity_type,
        "entity_key": entity_key,
        "action": action,
        "external_id": task.external_id,
        "url": task_url,
        "parent_external_id": parent_id or task.parent_id,
        "name": task.name or name,
        "status": status,
    }


def get_project_tracker_status(session: Session, project: Project) -> dict[str, Any]:
    """Return non-secret tracker configuration summary and link stats for a project."""
    root = Path(project.root_path)
    cfg = load_tracker_config(root)
    token_configured = bool(resolve_tracker_token(cfg, project.slug, repo_root=root))
    links = (
        session.execute(select(TrackerLink).where(TrackerLink.project_id == project.id)).scalars().all()
    )
    return {
        "project": project.slug,
        "provider": cfg["provider"],
        "enabled": bool(cfg.get("enabled", False)),
        "workspace_id": str(cfg.get("workspace_id") or ""),
        "list_id": str(cfg.get("board_id") or cfg.get("list_id") or ""),
        "board_id": str(cfg.get("board_id") or cfg.get("list_id") or ""),
        "sync_mode": str(cfg.get("sync_mode") or "auto"),
        "sync_on": list(cfg.get("sync_on") or []),
        "collapse_single_slice": bool(cfg.get("collapse_single_slice", True)),
        "token_configured": token_configured,
        "token_env": str(cfg.get("token_env") or ""),
        "token_file": str(cfg.get("token_file") or ""),
        "linked_adrs": sum(1 for lnk in links if lnk.entity_type == "adr"),
        "linked_jobs": sum(1 for lnk in links if lnk.entity_type == "job"),
        "error_count": sum(1 for lnk in links if lnk.last_error),
    }


def discover_project_tracker_lists(
    project: Project,
    *,
    workspace_id: str | None = None,
    token_override: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    root = Path(project.root_path)
    cfg = load_tracker_config(root)
    adapter = build_tracker_adapter(
        cfg,
        project_slug=project.slug,
        repo_root=root,
        token_override=token_override,
        http_client=http_client,
        require_list_id=False,
    )
    if not hasattr(adapter, "discover_lists"):
        raise TrackerError(
            f"Tracker provider '{adapter.provider}' does not support list discovery",
            status_code=400,
            code="discover_unsupported",
        )
    out = adapter.discover_lists(workspace_id=workspace_id)  # type: ignore[attr-defined]
    out["project"] = project.slug
    return out


def inspect_project_tracker(
    project: Project,
    *,
    token_override: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    root = Path(project.root_path)
    cfg = load_tracker_config(root)
    adapter = build_tracker_adapter(
        cfg,
        project_slug=project.slug,
        repo_root=root,
        token_override=token_override,
        http_client=http_client,
    )
    info = adapter.inspect_target()
    out = info.to_dict()
    out["project"] = project.slug
    out["enabled"] = bool(cfg.get("enabled", False))
    out["stage_map"] = dict(cfg.get("stage_map") or {})
    return out


def link_entity_to_tracker(
    session: Session,
    project: Project,
    *,
    entity_type: str,
    entity_key: str,
    external_id: str,
    external_url: str | None = None,
    parent_external_id: str | None = None,
) -> dict[str, Any]:
    if entity_type not in ("job", "adr"):
        raise ValueError(f"Unsupported entity_type '{entity_type}'")
    clean_ext_id = external_id.strip()
    if not clean_ext_id:
        raise ValueError("external_id is required")

    root = Path(project.root_path)
    cfg = load_tracker_config(root)
    provider = str(cfg.get("provider") or "none")
    if provider == "none":
        provider = "clickup"

    url = (external_url or "").strip() or (
        f"https://app.clickup.com/t/{clean_ext_id}" if provider == "clickup" else None
    )
    now = utc_now_iso()
    store = RepoBoardStore(root, project_slug=project.slug)
    if entity_type == "job":
        store.get_job(entity_key)
        _write_job_tracker_to_board(
            store,
            entity_key,
            provider=provider,
            external_id=clean_ext_id,
            url=url,
            parent_external_id=parent_external_id,
            synced_at=None,
        )
        store.emit_event(
            entity_key,
            "tracker.linked",
            {"provider": provider, "external_id": clean_ext_id, "url": url},
            runtime="tracker",
        )

    _save_repo_link(
        root,
        entity_type=entity_type,
        entity_key=entity_key,
        provider=provider,
        external_id=clean_ext_id,
        url=url,
        parent_external_id=parent_external_id,
        synced_at=None,
    )
    _upsert_link_row(
        session,
        project_id=project.id,
        entity_type=entity_type,
        entity_key=entity_key,
        provider=provider,
        external_id=clean_ext_id,
        external_url=url,
        parent_external_id=parent_external_id,
        last_synced_sha=None,
        last_synced_at=None,
        last_error=None,
        now=now,
    )
    ingest_project(session, project)
    return {
        "project": project.slug,
        "entity_type": entity_type,
        "entity_key": entity_key,
        "provider": provider,
        "external_id": clean_ext_id,
        "url": url,
    }


def sync_project_tracker(
    session: Session,
    project: Project,
    *,
    job_id: str | None = None,
    active_only: bool = False,
    dry_run: bool = False,
    force: bool = False,
    recreate: bool = False,
    token_override: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Sync ADR parent tasks and slice/standalone job specs for a project."""
    root = Path(project.root_path)
    cfg = load_tracker_config(root)
    provider = str(cfg.get("provider") or "none")
    if provider == "none":
        raise TrackerError(
            f"Project '{project.slug}' has no tracker configured in factory/config.json",
            status_code=400,
            code="tracker_not_configured",
        )
    if not dry_run and not cfg.get("enabled", False):
        raise TrackerError(
            f"Tracker sync is disabled for project '{project.slug}' (set tracker.enabled = true in factory/config.json)",
            status_code=400,
            code="tracker_disabled",
        )

    adapter: TrackerAdapter | None = None
    if not dry_run:
        adapter = build_tracker_adapter(
            cfg,
            project_slug=project.slug,
            repo_root=root,
            token_override=token_override,
            http_client=http_client,
        )

    policy = load_repo_policy(root, stack_hint=project.stack)
    store = RepoBoardStore(root, project_slug=project.slug)
    all_jobs = store.list_jobs()

    # Ensure DB has fresh board/artifact state before reading
    ingest_project(session, project)
    job_rows_by_key = {
        row.job_key: row
        for row in session.execute(select(Job).where(Job.project_id == project.id)).scalars().all()
    }

    if job_id:
        target_jobs = [j for j in all_jobs if j.get("id") == job_id]
        if not target_jobs:
            raise KeyError(f"Job '{job_id}' not found in project '{project.slug}'")
    elif active_only:
        target_jobs = [j for j in all_jobs if j.get("stage") not in ("merged", "failed")]
    else:
        target_jobs = list(all_jobs)

    # Group all board jobs by idea slug so parent ADR progress tables are always complete
    siblings_by_idea: dict[str, list[dict[str, Any]]] = {}
    for j in all_jobs:
        idea = j.get("idea")
        if isinstance(idea, dict) and idea.get("slug"):
            siblings_by_idea.setdefault(str(idea["slug"]), []).append(j)

    collapse_single = bool(cfg.get("collapse_single_slice", True))
    sync_spec = bool(cfg.get("sync_spec", True))
    sync_adr = bool(cfg.get("sync_adr", True))
    include_html_comments = (
        adapter.supports_html_comments if adapter is not None else (provider not in ("clickup", "monday"))
    )
    base_tags = [str(t).strip() for t in (cfg.get("tags") or []) if str(t).strip()]
    stage_map = cfg.get("stage_map") if isinstance(cfg.get("stage_map"), dict) else {}
    adr_stage_map = cfg.get("adr_stage_map") if isinstance(cfg.get("adr_stage_map"), dict) else {}

    synced_adrs: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for job in target_jobs:
        jkey = str(job.get("id") or "")
        if not jkey:
            continue
        idea = job.get("idea") if isinstance(job.get("idea"), dict) else None
        idea_slug = str(idea.get("slug") or "").strip() if idea else ""
        idea_n = int(idea.get("n") or 1) if idea else 1
        idea_m = int(idea.get("m") or 1) if idea else 1

        adr = resolve_adr_for_idea(root, policy, idea_slug) if (idea_slug and sync_adr) else None
        is_collapsed_single = bool(adr is not None and idea_m == 1 and collapse_single)
        needs_parent_adr = bool(adr is not None and not is_collapsed_single)

        parent_external_id: str | None = None
        if needs_parent_adr and adr is not None:
            if idea_slug not in synced_adrs:
                siblings = siblings_by_idea.get(idea_slug, [job])
                adr_stage = _derive_adr_stage(siblings, idea_m)
                adr_status = _map_status(adr_stage, adr_stage_map, fallback_map=stage_map)
                adr_name = f"[{adr.label}] {adr.title}"
                adr_body = _render_adr_parent_body(
                    project_slug=project.slug,
                    adr=adr,
                    sibling_jobs=siblings,
                    expected_total=idea_m,
                    include_html_comments=include_html_comments,
                )
                adr_tags = list(dict.fromkeys([*base_tags, "adr"]))
                try:
                    adr_res = _sync_single_entity(
                        session,
                        project=project,
                        root=root,
                        store=store,
                        adapter=adapter,
                        provider=provider,
                        entity_type="adr",
                        entity_key=idea_slug,
                        name=adr_name,
                        status=adr_status,
                        parent_id=None,
                        managed_block=adr_body,
                        tags=adr_tags,
                        dry_run=dry_run,
                        force=force,
                        recreate=recreate,
                    )
                    synced_adrs[idea_slug] = adr_res
                    results.append(adr_res)
                except TrackerError as exc:
                    errors.append({"entity_type": "adr", "entity_key": idea_slug, "error": str(exc)})
                    continue

            parent_info = synced_adrs.get(idea_slug)
            if parent_info:
                parent_external_id = parent_info.get("external_id") or (f"<new-adr:{idea_slug}>" if dry_run else None)

        spec_md = resolve_spec_for_job(session, root, job_rows_by_key.get(jkey), jkey) if sync_spec else None
        prefix = _job_prefix(jkey)
        title = str(job.get("title") or jkey)
        if is_collapsed_single and adr is not None:
            job_name = f"[{prefix}] [{adr.label}] {title}"
            job_tags = list(dict.fromkeys([*base_tags, "adr"]))
        elif needs_parent_adr:
            job_name = f"[{prefix}] [{idea_n}/{idea_m}] {title}"
            job_tags = list(base_tags)
        else:
            job_name = f"[{prefix}] {title}"
            job_tags = list(base_tags)

        job_status = _map_status(str(job.get("stage") or "spec"), stage_map)
        job_body = _render_job_body(
            project_slug=project.slug,
            job=job,
            spec_md=spec_md,
            adr=adr,
            include_adr_inline=is_collapsed_single,
            include_spec=sync_spec,
            include_html_comments=include_html_comments,
        )
        try:
            job_res = _sync_single_entity(
                session,
                project=project,
                root=root,
                store=store,
                adapter=adapter,
                provider=provider,
                entity_type="job",
                entity_key=jkey,
                name=job_name,
                status=job_status,
                parent_id=parent_external_id,
                managed_block=job_body,
                tags=job_tags,
                dry_run=dry_run,
                force=force,
                recreate=recreate,
            )
            job_res["mode"] = (
                "combined-adr-spec"
                if is_collapsed_single
                else ("subtask" if needs_parent_adr else "standalone")
            )
            results.append(job_res)
        except TrackerError as exc:
            errors.append({"entity_type": "job", "entity_key": jkey, "error": str(exc)})

    if not dry_run:
        ingest_project(session, project)

    return {
        "project": project.slug,
        "provider": provider,
        "dry_run": dry_run,
        "synced_count": sum(1 for r in results if r["action"] in ("created", "updated", "recreated")),
        "unchanged_count": sum(1 for r in results if r["action"] == "unchanged"),
        "planned_count": sum(1 for r in results if str(r["action"]).startswith("would_")),
        "error_count": len(errors),
        "items": results,
        "errors": errors,
    }


def set_project_tracker_mode(session: Session, project: Project, sync_mode: str) -> dict[str, Any]:
    """Toggle tracker.sync_mode ('auto' | 'manual') in the project's factory/config.json."""
    clean_mode = sync_mode.strip().lower()
    if clean_mode not in ("auto", "manual"):
        raise ValueError("sync_mode must be 'auto' or 'manual'")
    root = Path(project.root_path)
    cfg_path = root / "factory" / "config.json"
    repo_cfg = load_repo_config(root)
    tracker_section = repo_cfg.get("tracker")
    if not isinstance(tracker_section, dict) or str(tracker_section.get("provider") or "none") == "none":
        raise TrackerError(
            f"Project '{project.slug}' has no tracker configured in factory/config.json",
            status_code=400,
            code="tracker_not_configured",
        )
    tracker_section["sync_mode"] = clean_mode
    repo_cfg["tracker"] = tracker_section
    atomic_write_text(cfg_path, json.dumps(repo_cfg, indent=2) + "\n")
    return get_project_tracker_status(session, project)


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

    # Default: initialize a factory job and auto-link it to the pulled ticket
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


def maybe_auto_sync_job(root: Path, job_id: str, stage: str) -> dict[str, Any] | None:
    """Best-effort auto-sync called on stage transitions; never raises."""
    try:
        cfg = load_tracker_config(root)
        if not cfg.get("enabled", False):
            return None
        if str(cfg.get("provider") or "none") == "none":
            return None
        if str(cfg.get("sync_mode") or "auto").lower() != "auto":
            return None
        sync_on = [str(s).strip() for s in (cfg.get("sync_on") or [])]
        if stage not in sync_on:
            return None

        resolved_root = str(root.resolve())
        slug_hint = detect_project(root)["slug"]
        if not resolve_tracker_token(cfg, slug_hint, repo_root=root):
            return None

        engine = create_db_engine()
        init_db(engine)
        with session_scope(engine) as session:
            sync_projects_from_config(session)
            proj = session.execute(select(Project).where(Project.root_path == resolved_root)).scalar_one_or_none()
            if proj is None:
                return None
            return sync_project_tracker(session, proj, job_id=job_id)
    except Exception:
        return None
