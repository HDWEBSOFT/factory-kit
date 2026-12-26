"""System, project, search, backlog, and tracker API routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from sqlalchemy import select

from factory_kit import __version__
from factory_kit.adapters.forge import sync_project
from factory_kit.adapters.tracker.base import TrackerError
from factory_kit.backlog import collect_backlog, read_idea_document
from factory_kit.config import load_tracker_config
from factory_kit.db.models import Job, JobCheck, Project
from factory_kit.ingest import ingest_project, sync_projects_from_config
from factory_kit.search import search_artifacts
from factory_kit.server.schemas import TrackerLinkBody, TrackerModeBody, TrackerSyncBody
from factory_kit.server.security import _enforce_local_mutation, _is_local_host, _is_local_origin
from factory_kit.server.serializers import _parse_csv_slugs, _validate_artifact_rel_path
from factory_kit.server.watchers import ServerContext
from factory_kit.tracker_sync import (
    get_project_tracker_status,
    inspect_project_tracker,
    link_entity_to_tracker,
    set_project_tracker_mode,
    sync_project_tracker,
)


def register_project_routes(app: FastAPI, ctx: ServerContext) -> None:
    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__}

    @app.get("/api/csrf-token")
    def get_csrf_token(request: Request) -> dict[str, str]:
        if not _is_local_host(request.headers.get("host")) or not _is_local_origin(request.headers.get("origin")):
            raise HTTPException(status_code=403, detail="Disallowed origin")
        return {"token": ctx.csrf_token}

    @app.get("/api/verify-queue")
    def api_verify_queue() -> dict[str, Any]:
        return ctx.collect_combined_verify_queue()

    @app.get("/api/machines")
    def api_machines(refresh: bool = Query(default=False)) -> dict[str, Any]:
        return ctx.collect_machines_snapshot(use_cache=not refresh)

    @app.get("/api/projects")
    def list_projects() -> dict[str, Any]:
        with ctx.session_factory() as session:
            projects = session.execute(select(Project).order_by(Project.slug)).scalars().all()
            out: list[dict[str, Any]] = []
            for p in projects:
                jobs = session.execute(select(Job).where(Job.project_id == p.id)).scalars().all()
                active_cnt = sum(1 for j in jobs if j.stage not in ("merged", "failed"))
                needs_human_cnt = sum(1 for j in jobs if j.stage == "needs-human")
                open_checks_cnt = len(
                    session.execute(
                        select(JobCheck.id)
                        .join(Job, JobCheck.job_id == Job.id)
                        .where(Job.project_id == p.id, JobCheck.status.in_(("open", "failed")))
                    )
                    .scalars()
                    .all()
                )
                tcfg = load_tracker_config(Path(p.root_path))
                out.append(
                    {
                        "slug": p.slug,
                        "name": p.name,
                        "root_path": p.root_path,
                        "stack": p.stack,
                        "forge": p.forge,
                        "base_branch": p.base_branch,
                        "tracker_provider": tcfg.get("provider", "none"),
                        "tracker_enabled": bool(tcfg.get("enabled", False)),
                        "total_jobs": len(jobs),
                        "active_jobs": active_cnt,
                        "needs_human": needs_human_cnt,
                        "open_checks": open_checks_cnt,
                        "last_synced_at": p.last_synced_at,
                    }
                )
            return {"projects": out}

    @app.post("/api/projects/{slug}/ingest")
    def trigger_ingest(slug: str) -> dict[str, Any]:
        with ctx.session_factory() as session:
            sync_projects_from_config(session)
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            res = ingest_project(session, proj)
            session.commit()
        ctx.broadcast("board.updated", {"project": slug})
        return res

    @app.post("/api/projects/{slug}/sync")
    def trigger_project_sync(slug: str) -> dict[str, Any]:
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            res = sync_project(session, proj)
            session.commit()
        ctx.broadcast("board.updated", {"project": slug, "sync": res})
        return res

    @app.post("/api/sync-all")
    def trigger_sync_all() -> dict[str, Any]:
        with ctx.session_factory() as session:
            projects = sync_projects_from_config(session)
            results = [sync_project(session, p) for p in projects]
            session.commit()
        ctx.broadcast("board.updated", {"sync_all": True})
        return {"results": results}

    @app.get("/api/projects/{slug}/tracker/status")
    def api_tracker_status(slug: str) -> dict[str, Any]:
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            return get_project_tracker_status(session, proj)

    @app.post("/api/projects/{slug}/tracker/mode")
    def api_tracker_mode(slug: str, body: TrackerModeBody, request: Request) -> dict[str, Any]:
        _enforce_local_mutation(request, ctx.csrf_token)
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            try:
                res = set_project_tracker_mode(session, proj, body.sync_mode)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except TrackerError as exc:
                raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
            session.commit()
        ctx.broadcast("board.updated", {"project": slug, "tracker_mode": res.get("sync_mode")})
        return res

    @app.get("/api/search")
    def api_search(
        q: str = Query(default=""),
        project: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
        limit: int = Query(default=25, ge=1, le=100),
    ) -> dict[str, Any]:
        with ctx.session_factory() as session:
            return search_artifacts(
                session,
                q,
                project=project,
                exclude=_parse_csv_slugs(exclude),
                limit=limit,
            )

    @app.get("/api/backlog")
    def api_backlog(
        project: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
        status: str = Query(default="all"),
        q: str | None = Query(default=None),
    ) -> dict[str, Any]:
        with ctx.session_factory() as session:
            return collect_backlog(
                session,
                project=project,
                exclude=_parse_csv_slugs(exclude),
                status=status,
                q=q,
            )

    @app.get("/api/projects/{slug}/ideas/{rel_path:path}")
    def api_project_idea(slug: str, rel_path: str) -> dict[str, Any]:
        clean_rel = _validate_artifact_rel_path(rel_path)
        if not (clean_rel.startswith("ideas/") and clean_rel.lower().endswith(".md")):
            raise HTTPException(status_code=403, detail="Only markdown files under factory/ideas/ are accessible")
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            root = Path(proj.root_path)
        doc = read_idea_document(root, clean_rel)
        if doc is None:
            raise HTTPException(status_code=404, detail="Idea/ADR document not found")
        return {"project": slug, **doc}

    @app.get("/api/projects/{slug}/tracker/inspect")
    def api_tracker_inspect(slug: str) -> dict[str, Any]:
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            try:
                return inspect_project_tracker(proj)
            except TrackerError as exc:
                raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc

    @app.post("/api/projects/{slug}/tracker/sync")
    def api_project_tracker_sync(slug: str, request: Request, body: TrackerSyncBody | None = None) -> dict[str, Any]:
        _enforce_local_mutation(request, ctx.csrf_token)
        payload = body or TrackerSyncBody()
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            try:
                res = sync_project_tracker(
                    session,
                    proj,
                    job_id=payload.job_id,
                    active_only=payload.active_only,
                    dry_run=payload.dry_run,
                    force=payload.force,
                    recreate=payload.recreate,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except TrackerError as exc:
                raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
            session.commit()
        if not payload.dry_run:
            ctx.broadcast("board.updated", {"project": slug, "tracker_sync": True})
        return res

    @app.post("/api/jobs/{project_slug}/{job_key}/tracker/sync")
    def api_job_tracker_sync(
        project_slug: str,
        job_key: str,
        request: Request,
        body: TrackerSyncBody | None = None,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, ctx.csrf_token)
        payload = body or TrackerSyncBody()
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{project_slug}' not found")
            try:
                res = sync_project_tracker(
                    session,
                    proj,
                    job_id=job_key,
                    dry_run=payload.dry_run,
                    force=payload.force,
                    recreate=payload.recreate,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except TrackerError as exc:
                raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
            session.commit()
        if not payload.dry_run:
            ctx.broadcast("board.updated", {"project": project_slug, "job_id": job_key, "tracker_sync": True})
        return res

    @app.post("/api/jobs/{project_slug}/{job_key}/tracker/link")
    def api_job_tracker_link(
        project_slug: str,
        job_key: str,
        body: TrackerLinkBody,
        request: Request,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, ctx.csrf_token)
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{project_slug}' not found")
            try:
                res = link_entity_to_tracker(
                    session,
                    proj,
                    entity_type="job",
                    entity_key=job_key,
                    external_id=body.external_id,
                    external_url=body.url,
                    parent_external_id=body.parent_external_id,
                )
            except (KeyError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            session.commit()
        ctx.broadcast("board.updated", {"project": project_slug, "job_id": job_key, "tracker_linked": True})
        return res
