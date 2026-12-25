"""Outbound tracker synchronization, remote inspection/discovery, and auto-sync hook."""

from __future__ import annotations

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
)
from factory_kit.adapters.tracker.registry import build_tracker_adapter
from factory_kit.config import (
    detect_project,
    load_repo_policy,
    load_tracker_config,
    resolve_tracker_token,
    utc_now_iso,
)
from factory_kit.db.models import Job, Project
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import RepoBoardStore, ingest_project, sync_projects_from_config
from factory_kit.tracker_sync.links import (
    _get_or_init_link,
    _save_repo_link,
    _upsert_link_row,
    _write_job_tracker_to_board,
)
from factory_kit.tracker_sync.render import (
    _derive_adr_stage,
    _job_prefix,
    _looks_like_factory_title,
    _map_status,
    _payload_sha,
    _render_adr_parent_body,
    _render_job_body,
    resolve_adr_for_idea,
    resolve_spec_for_job,
)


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
