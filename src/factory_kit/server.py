"""FastAPI backend + SSE live streams + static React SPA serving."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import time
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select

from factory_kit import __version__
from factory_kit.adapters.forge import sync_project
from factory_kit.adapters.herdr import (
    HerdrError,
    focus_agent,
    herdr_status,
    list_agents,
    read_agent_output,
    report_job_metadata,
    resolve_agent_for_job,
    send_keys,
    send_prompt,
)
from factory_kit.adapters.tracker.base import TrackerError
from factory_kit.backlog import collect_backlog, read_idea_document
from factory_kit.config import get_machines_config, load_remote_config, load_tracker_config, utc_now_iso
from factory_kit.db.models import Event, Job, JobArtifact, JobCheck, JobReview, JobTokenUsage, Project, TrackerLink
from factory_kit.db.session import create_db_engine, init_db, make_session_factory
from factory_kit.ingest import (
    ingest_all,
    ingest_project,
    mutate_repo_check,
    record_repo_agent_event,
    sync_projects_from_config,
    update_repo_job_runtime,
    verify_all_repo_checks,
)
from factory_kit.remote import inspect_all_machines
from factory_kit.search import search_artifacts
from factory_kit.token_usage.queries import (
    aggregate_usage_stats,
    summarize_job_usage_compact,
    summarize_job_usage_detail,
)
from factory_kit.token_usage.store import collect_for_job
from factory_kit.tracker_sync import (
    get_project_tracker_status,
    inspect_project_tracker,
    link_entity_to_tracker,
    set_project_tracker_mode,
    sync_project_tracker,
)
from factory_kit.verify_queue import get_verify_queue_state


class CheckNoteBody(BaseModel):
    note: str | None = None


class AgentBindBody(BaseModel):
    pane_id: str | None = None


class AgentPromptBody(BaseModel):
    text: str
    force: bool = False


class ProjectAgentPromptBody(BaseModel):
    pane_id: str
    text: str
    force: bool = False


class AgentKeysBody(BaseModel):
    keys: list[str]


class TrackerSyncBody(BaseModel):
    job_id: str | None = None
    active_only: bool = False
    dry_run: bool = False
    force: bool = False
    recreate: bool = False


class TrackerLinkBody(BaseModel):
    external_id: str
    url: str | None = None
    parent_external_id: str | None = None


class TrackerModeBody(BaseModel):
    sync_mode: str


_ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})


def _is_local_host(raw_host: str | None) -> bool:
    if not raw_host:
        return False
    host_only = raw_host.strip().lower()
    if host_only.startswith("["):
        end = host_only.find("]")
        host_only = host_only[1:end] if end != -1 else host_only
    elif ":" in host_only:
        host_only = host_only.split(":", 1)[0]
    return host_only in _ALLOWED_LOCAL_HOSTS


def _is_local_origin(raw_origin: str | None) -> bool:
    if not raw_origin:
        return True
    parsed = urlparse(raw_origin)
    if parsed.scheme not in ("http", "https"):
        return False
    return (parsed.hostname or "").lower() in _ALLOWED_LOCAL_HOSTS


def _enforce_local_mutation(request: Request, expected_token: str) -> None:
    if not _is_local_host(request.headers.get("host")):
        raise HTTPException(status_code=403, detail="Disallowed Host header for local agent control")
    origin = request.headers.get("origin")
    if origin and not _is_local_origin(origin):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    provided = request.headers.get("x-factory-token") or ""
    if not provided or not hmac.compare_digest(provided, expected_token):
        raise HTTPException(status_code=403, detail="Missing or invalid X-Factory-Token")


def _resolve_web_dist() -> Path | None:
    env_dist = os.environ.get("FACTORY_KIT_WEB_DIST")
    if env_dist:
        p = Path(env_dist).expanduser().resolve()
        if p.exists():
            return p
    pkg_dist = Path(__file__).resolve().parent / "web_dist"
    if pkg_dist.exists():
        return pkg_dist
    repo_dist = Path(__file__).resolve().parents[2] / "web" / "dist"
    if repo_dist.exists():
        return repo_dist
    return None


def _serialize_tracker_link(
    link: TrackerLink | None,
    raw_tracker_json: str | None,
    parent_link: TrackerLink | None = None,
) -> dict[str, Any] | None:
    if link is not None:
        return {
            "provider": link.provider,
            "external_id": link.external_id,
            "url": link.external_url,
            "parent_external_id": link.parent_external_id,
            "parent_url": parent_link.external_url if parent_link is not None else None,
            "last_synced_at": link.last_synced_at,
            "last_error": link.last_error,
        }
    if raw_tracker_json:
        try:
            parsed = json.loads(raw_tracker_json)
            if isinstance(parsed, dict) and parsed.get("external_id"):
                return {
                    "provider": parsed.get("provider"),
                    "external_id": parsed.get("external_id"),
                    "url": parsed.get("url"),
                    "parent_external_id": parsed.get("parent_external_id"),
                    "parent_url": parent_link.external_url if parent_link is not None else None,
                    "last_synced_at": parsed.get("last_synced_at"),
                    "last_error": None,
                }
        except json.JSONDecodeError:
            pass
    return None


def _serialize_job(
    job: Job,
    project: Project,
    checks: list[JobCheck] | None = None,
    tracker_link: TrackerLink | None = None,
    parent_tracker_link: TrackerLink | None = None,
    usage_rows: list[JobTokenUsage] | None = None,
) -> dict[str, Any]:
    job_checks = checks if checks is not None else list(job.checks)
    open_checks = sum(1 for c in job_checks if c.status in ("open", "failed"))
    usage_compact = summarize_job_usage_compact(usage_rows) if usage_rows else None
    return {
        "project": project.slug,
        "project_name": project.name,
        "stack": project.stack,
        "forge": project.forge,
        "id": job.job_key,
        "title": job.title,
        "branch": job.branch,
        "worktree": job.worktree,
        "stage": job.stage,
        "round": job.round,
        "ui": job.ui,
        "decision": job.decision,
        "draft_pr": job.draft_pr,
        "pr": job.pr_url,
        "note": job.note,
        "idea": (
            {"slug": job.idea_slug, "n": job.idea_n, "m": job.idea_m}
            if job.idea_slug
            else None
        ),
        "current_round_head_sha": job.current_round_head_sha,
        "verify": json.loads(job.verify_json) if job.verify_json else None,
        "verify_status": job.verify_status,
        "verify_duration_s": job.verify_duration_s,
        "active_seconds": job.active_seconds,
        "wait_seconds": job.wait_seconds,
        "stage_durations": json.loads(job.stage_durations_json),
        "skipped_gates": json.loads(job.skipped_gates_json),
        "reviews": json.loads(job.reviews_json),
        "history": json.loads(job.history_json),
        "runtime": json.loads(job.runtime_json) if job.runtime_json else None,
        "tracker": _serialize_tracker_link(tracker_link, job.tracker_json, parent_tracker_link),
        "usage": usage_compact,
        "open_checks": open_checks,
        "total_checks": len(job_checks),
        "started_at": job.started_at,
        "stage_entered_at": job.stage_entered_at,
        "updated": job.updated_at,
    }


def _list_job_artifacts(project_root: Path, job_key: str) -> list[str]:
    job_dir = (project_root / "factory" / "jobs" / job_key).resolve()
    if not job_dir.exists() or not job_dir.is_dir():
        return []
    files: list[str] = []
    for p in sorted(job_dir.rglob("*")):
        if not p.is_file():
            continue
        try:
            rel = p.resolve().relative_to(job_dir).as_posix()
        except ValueError:
            continue
        if p.suffix.lower() in (".md", ".log", ".txt", ".json", ".xml"):
            files.append(rel)
    return files


def _validate_artifact_rel_path(rel_path: str) -> str:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise HTTPException(status_code=400, detail="Invalid artifact path")
    parts = [p for p in rel_path.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise HTTPException(status_code=403, detail="Artifact path escapes job directory")
    return "/".join(parts)


def _try_disk_artifact_path(project_root: Path, job_key: str, rel_path: str) -> Path | None:
    clean_rel = _validate_artifact_rel_path(rel_path)
    job_dir = (project_root / "factory" / "jobs" / job_key).resolve()
    candidate = (job_dir / clean_rel).resolve()
    if not candidate.is_relative_to(job_dir):
        raise HTTPException(status_code=403, detail="Artifact path escapes job directory")
    if candidate.exists() and candidate.is_file():
        return candidate
    return None


def _parse_csv_slugs(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def create_app(
    database_url: str | None = None,
    watch: bool = True,
    csrf_token: str | None = None,
) -> FastAPI:
    engine = create_db_engine(database_url)
    session_factory = make_session_factory(engine)
    subscribers: set[asyncio.Queue[str]] = set()
    active_csrf_token = csrf_token or secrets.token_urlsafe(32)

    def broadcast(event_name: str, payload: dict[str, Any]) -> None:
        msg = f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"
        for q in list(subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(msg)

    async def _watch_loop() -> None:
        try:
            from watchfiles import awatch
        except ImportError:
            return

        while True:
            watch_dirs: list[Path] = []
            with session_factory() as session:
                for p in session.execute(select(Project)).scalars().all():
                    fdir = Path(p.root_path) / "factory"
                    if fdir.exists():
                        watch_dirs.append(fdir)
            if not watch_dirs:
                await asyncio.sleep(5)
                continue
            try:
                async for changes in awatch(*watch_dirs, debounce=400, step=100):
                    changed_paths = [str(c[1]) for c in changes]
                    with session_factory() as session:
                        sync_res = ingest_all(session)
                        session.commit()
                    broadcast("board.updated", {"changed": changed_paths[:5], "ingested": sync_res})
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(2)

    machines_cache: dict[str, Any] = {"ts": 0.0, "data": None}
    machines_cache_ttl_s = 5.0

    def _collect_machines_snapshot(*, use_cache: bool = True) -> dict[str, Any]:
        now_m = time.monotonic()
        if use_cache and machines_cache["data"] is not None and (now_m - float(machines_cache["ts"])) < machines_cache_ttl_s:
            return machines_cache["data"]

        base = inspect_all_machines(None)
        by_id: dict[str, dict[str, Any]] = {}
        for row in base.get("machines") or []:
            mid = str(row["id"])
            by_id[mid] = {
                **row,
                "projects": [],
                "verify_queue": get_verify_queue_state(machine=mid),
            }

        with session_factory() as session:
            projects = session.execute(select(Project).order_by(Project.slug)).scalars().all()
            for p in projects:
                rcfg = load_remote_config(Path(p.root_path))
                default_vm = str(rcfg.get("verify_machine") or "").strip()
                p_machines = rcfg.get("machines") or {}
                for mid, m_entry in p_machines.items():
                    if mid not in by_id:
                        by_id[mid] = {
                            "id": mid,
                            "hc_machine": mid,
                            "online": False,
                            "status": "not_in_hc",
                            "global_configured": False,
                            "project_root_path": None,
                            "verify_max_concurrent": None,
                            "pytest_workers": None,
                            "vitest_workers": None,
                            "fallback_to_local": False,
                            "projects": [],
                            "verify_queue": get_verify_queue_state(machine=mid),
                        }
                    by_id[mid]["projects"].append(
                        {
                            "slug": p.slug,
                            "name": p.name,
                            "verify_default": default_vm == mid,
                            "root_path": m_entry.get("root_path"),
                        }
                    )

        payload = {
            "hc_ready": bool(base.get("hc_ready", False)),
            "hc_error": base.get("hc_error"),
            "machines": [by_id[k] for k in sorted(by_id.keys())],
        }
        machines_cache["ts"] = now_m
        machines_cache["data"] = payload
        return payload

    def _collect_combined_verify_queue() -> dict[str, Any]:
        local_q = get_verify_queue_state()
        remote_queues: dict[str, dict[str, Any]] = {}
        seen_ids: set[str] = set(get_machines_config().keys())
        with session_factory() as session:
            projects = session.execute(select(Project)).scalars().all()
            for p in projects:
                rcfg = load_remote_config(Path(p.root_path))
                seen_ids.update((rcfg.get("machines") or {}).keys())
                vm = str(rcfg.get("verify_machine") or "").strip()
                if vm:
                    seen_ids.add(vm)
        for mid in sorted(seen_ids):
            rq = get_verify_queue_state(machine=mid)
            if rq.get("active") or rq.get("queued"):
                remote_queues[mid] = rq
        return {**local_q, "remote_queues": remote_queues}

    async def _runtime_watch_loop() -> None:
        last_digest = ""
        while True:
            await asyncio.sleep(3.0)
            if not subscribers:
                continue
            try:
                herdr = await asyncio.to_thread(herdr_status)
                queue = await asyncio.to_thread(_collect_combined_verify_queue)
                machines_snap = await asyncio.to_thread(_collect_machines_snapshot)
                summary = {
                    "herdr_available": herdr.get("available", False),
                    "agents": [
                        (a.get("pane_id"), a.get("status"), a.get("focused"))
                        for a in (herdr.get("agents") or [])
                    ],
                    "active": [(e.get("project"), e.get("job_id")) for e in queue.get("active", [])],
                    "queued": [(e.get("project"), e.get("job_id")) for e in queue.get("queued", [])],
                    "remote_active": [
                        (mid, e.get("project"), e.get("job_id"))
                        for mid, rq in sorted((queue.get("remote_queues") or {}).items())
                        for e in (rq.get("active") or [])
                    ],
                    "machines": [
                        (m.get("id"), m.get("online"), m.get("status"))
                        for m in (machines_snap.get("machines") or [])
                    ],
                }
                digest = hashlib.sha256(json.dumps(summary, sort_keys=True).encode()).hexdigest()
                if digest != last_digest:
                    last_digest = digest
                    broadcast("runtime.updated", summary)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(2.0)

    async def _initial_ingest_and_watch() -> None:
        def _run_initial_ingest() -> list[dict[str, Any]]:
            with session_factory() as session:
                res = ingest_all(session)
                session.commit()
                return res

        with contextlib.suppress(Exception):
            sync_res = await asyncio.to_thread(_run_initial_ingest)
            broadcast("board.updated", {"initial_ingest": True, "ingested": sync_res})
        await _watch_loop()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(engine)
        watcher_task: asyncio.Task[None] | None = None
        runtime_task: asyncio.Task[None] | None = None
        if watch:
            # Non-blocking startup so /api/health responds immediately while ingesting in background
            watcher_task = asyncio.create_task(_initial_ingest_and_watch())
            runtime_task = asyncio.create_task(_runtime_watch_loop())
        else:
            with session_factory() as session:
                ingest_all(session)
                session.commit()
        try:
            yield
        finally:
            for task in (watcher_task, runtime_task):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    app = FastAPI(title="Factory Kit", version=__version__, lifespan=lifespan)
    app.state.csrf_token = active_csrf_token

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__}

    @app.get("/api/csrf-token")
    def get_csrf_token(request: Request) -> dict[str, str]:
        if not _is_local_host(request.headers.get("host")) or not _is_local_origin(request.headers.get("origin")):
            raise HTTPException(status_code=403, detail="Disallowed origin")
        return {"token": active_csrf_token}

    @app.get("/api/herdr/status")
    def api_herdr_status() -> dict[str, Any]:
        return herdr_status()

    @app.get("/api/verify-queue")
    def api_verify_queue() -> dict[str, Any]:
        return _collect_combined_verify_queue()

    @app.get("/api/machines")
    def api_machines(refresh: bool = Query(default=False)) -> dict[str, Any]:
        return _collect_machines_snapshot(use_cache=not refresh)

    @app.get("/api/projects")
    def list_projects() -> dict[str, Any]:
        with session_factory() as session:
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
        with session_factory() as session:
            sync_projects_from_config(session)
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            res = ingest_project(session, proj)
            session.commit()
        broadcast("board.updated", {"project": slug})
        return res

    @app.post("/api/projects/{slug}/sync")
    def trigger_project_sync(slug: str) -> dict[str, Any]:
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            res = sync_project(session, proj)
            session.commit()
        broadcast("board.updated", {"project": slug, "sync": res})
        return res

    @app.post("/api/sync-all")
    def trigger_sync_all() -> dict[str, Any]:
        with session_factory() as session:
            projects = sync_projects_from_config(session)
            results = [sync_project(session, p) for p in projects]
            session.commit()
        broadcast("board.updated", {"sync_all": True})
        return {"results": results}

    @app.get("/api/projects/{slug}/tracker/status")
    def api_tracker_status(slug: str) -> dict[str, Any]:
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            return get_project_tracker_status(session, proj)

    @app.post("/api/projects/{slug}/tracker/mode")
    def api_tracker_mode(slug: str, body: TrackerModeBody, request: Request) -> dict[str, Any]:
        _enforce_local_mutation(request, active_csrf_token)
        with session_factory() as session:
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
        broadcast("board.updated", {"project": slug, "tracker_mode": res.get("sync_mode")})
        return res

    @app.get("/api/search")
    def api_search(
        q: str = Query(default=""),
        project: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
        limit: int = Query(default=25, ge=1, le=100),
    ) -> dict[str, Any]:
        with session_factory() as session:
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
        with session_factory() as session:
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
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            root = Path(proj.root_path)
        doc = read_idea_document(root, clean_rel)
        if doc is None:
            raise HTTPException(status_code=404, detail="Idea/ADR document not found")
        return {"project": slug, **doc}

    @app.post("/api/projects/{slug}/agent/prompt")
    def api_project_agent_prompt(
        slug: str,
        body: ProjectAgentPromptBody,
        request: Request,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, active_csrf_token)
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
        pane_id = body.pane_id.strip()
        if not pane_id:
            raise HTTPException(status_code=400, detail="pane_id is required")
        try:
            res = send_prompt(pane_id, body.text, force=body.force)
        except HerdrError as exc:
            raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
        broadcast("runtime.updated", {"project": slug, "pane_id": pane_id})
        return res

    @app.get("/api/projects/{slug}/tracker/inspect")
    def api_tracker_inspect(slug: str) -> dict[str, Any]:
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
            try:
                return inspect_project_tracker(proj)
            except TrackerError as exc:
                raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc

    @app.post("/api/projects/{slug}/tracker/sync")
    def api_project_tracker_sync(slug: str, request: Request, body: TrackerSyncBody | None = None) -> dict[str, Any]:
        _enforce_local_mutation(request, active_csrf_token)
        payload = body or TrackerSyncBody()
        with session_factory() as session:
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
            broadcast("board.updated", {"project": slug, "tracker_sync": True})
        return res

    @app.post("/api/jobs/{project_slug}/{job_key}/tracker/sync")
    def api_job_tracker_sync(
        project_slug: str,
        job_key: str,
        request: Request,
        body: TrackerSyncBody | None = None,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, active_csrf_token)
        payload = body or TrackerSyncBody()
        with session_factory() as session:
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
            broadcast("board.updated", {"project": project_slug, "job_id": job_key, "tracker_sync": True})
        return res

    @app.post("/api/jobs/{project_slug}/{job_key}/tracker/link")
    def api_job_tracker_link(
        project_slug: str,
        job_key: str,
        body: TrackerLinkBody,
        request: Request,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, active_csrf_token)
        with session_factory() as session:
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
        broadcast("board.updated", {"project": project_slug, "job_id": job_key, "tracker_linked": True})
        return res

    @app.get("/api/jobs")
    def list_jobs(
        project: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
        stage: str | None = Query(default=None),
        decision: str | None = Query(default=None),
        q: str | None = Query(default=None),
    ) -> dict[str, Any]:
        with session_factory() as session:
            stmt = select(Job, Project).join(Project, Job.project_id == Project.id)
            if project and project != "all":
                stmt = stmt.where(Project.slug == project)
            excluded = _parse_csv_slugs(exclude)
            if excluded:
                stmt = stmt.where(Project.slug.notin_(excluded))
            if stage and stage != "all":
                stmt = stmt.where(Job.stage == stage)
            if decision and decision != "all":
                stmt = stmt.where(Job.decision == decision)
            rows = session.execute(stmt.order_by(Job.updated_at.desc(), Job.id.desc())).all()

            job_ids = [j.id for j, _ in rows]
            checks_by_job: dict[int, list[JobCheck]] = {jid: [] for jid in job_ids}
            usage_by_job: dict[int, list[JobTokenUsage]] = {jid: [] for jid in job_ids}
            if job_ids:
                all_checks = session.execute(select(JobCheck).where(JobCheck.job_id.in_(job_ids))).scalars().all()
                for c in all_checks:
                    checks_by_job.setdefault(c.job_id, []).append(c)
                all_usage = session.execute(select(JobTokenUsage).where(JobTokenUsage.job_id.in_(job_ids))).scalars().all()
                for u in all_usage:
                    usage_by_job.setdefault(u.job_id, []).append(u)

            proj_ids = list({p.id for _, p in rows})
            job_links: dict[tuple[int, str], TrackerLink] = {}
            adr_links: dict[tuple[int, str], TrackerLink] = {}
            if proj_ids:
                all_links = (
                    session.execute(select(TrackerLink).where(TrackerLink.project_id.in_(proj_ids))).scalars().all()
                )
                for lnk in all_links:
                    if lnk.entity_type == "job":
                        job_links[(lnk.project_id, lnk.entity_key)] = lnk
                    elif lnk.entity_type == "adr":
                        adr_links[(lnk.project_id, lnk.entity_key)] = lnk

            needle = (q or "").strip().lower()
            out: list[dict[str, Any]] = []
            for j, p in rows:
                if needle:
                    hay = f"{p.slug} {j.job_key} {j.title} {j.idea_slug or ''} {j.note}".lower()
                    if needle not in hay:
                        continue
                t_link = job_links.get((p.id, j.job_key))
                p_link = adr_links.get((p.id, j.idea_slug)) if j.idea_slug else None
                out.append(
                    _serialize_job(
                        j,
                        p,
                        checks=checks_by_job.get(j.id, []),
                        tracker_link=t_link,
                        parent_tracker_link=p_link,
                        usage_rows=usage_by_job.get(j.id, []),
                    )
                )
            return {"jobs": out, "total": len(out)}

    @app.get("/api/jobs/{project_slug}/{job_key}")
    def get_job_detail(project_slug: str, job_key: str) -> dict[str, Any]:
        with session_factory() as session:
            row = session.execute(
                select(Job, Project)
                .join(Project, Job.project_id == Project.id)
                .where(Project.slug == project_slug, Job.job_key == job_key)
            ).first()
            if row is None:
                raise HTTPException(status_code=404, detail="Job not found")
            job, proj = row
            checks = session.execute(select(JobCheck).where(JobCheck.job_id == job.id).order_by(JobCheck.id)).scalars().all()
            reviews = (
                session.execute(
                    select(JobReview).where(JobReview.job_id == job.id).order_by(JobReview.round, JobReview.reviewer)
                )
                .scalars()
                .all()
            )
            events = (
                session.execute(
                    select(Event)
                    .where(Event.project_id == proj.id, Event.job_key == job.job_key)
                    .order_by(Event.ts, Event.id)
                )
                .scalars()
                .all()
            )
            t_link = session.execute(
                select(TrackerLink).where(
                    TrackerLink.project_id == proj.id,
                    TrackerLink.entity_type == "job",
                    TrackerLink.entity_key == job.job_key,
                )
            ).scalar_one_or_none()
            p_link = (
                session.execute(
                    select(TrackerLink).where(
                        TrackerLink.project_id == proj.id,
                        TrackerLink.entity_type == "adr",
                        TrackerLink.entity_key == job.idea_slug,
                    )
                ).scalar_one_or_none()
                if job.idea_slug
                else None
            )
            usage_rows = (
                session.execute(
                    select(JobTokenUsage)
                    .where(JobTokenUsage.job_id == job.id)
                    .order_by(JobTokenUsage.round, JobTokenUsage.role, JobTokenUsage.model)
                )
                .scalars()
                .all()
            )
            data = _serialize_job(
                job,
                proj,
                checks=checks,
                tracker_link=t_link,
                parent_tracker_link=p_link,
                usage_rows=usage_rows,
            )
            data["usage_detail"] = summarize_job_usage_detail(usage_rows)
            data["tracker_config"] = get_project_tracker_status(session, proj)
            data["checks"] = [
                {
                    "ac": c.ac,
                    "text": c.text,
                    "how": c.how,
                    "status": c.status,
                    "date": c.verified_date,
                    "note": c.note,
                }
                for c in checks
            ]
            data["review_rows"] = [
                {
                    "round": r.round,
                    "reviewer": r.reviewer,
                    "verdict": r.verdict,
                    "head_sha": r.head_sha,
                    "report_path": r.report_path,
                }
                for r in reviews
            ]
            data["events"] = [
                {
                    "ts": e.ts,
                    "event": e.event,
                    "agent_runtime": e.agent_runtime,
                    "data": json.loads(e.data_json),
                }
                for e in events
            ]
            disk_artifacts = _list_job_artifacts(Path(proj.root_path), job.job_key)
            db_artifacts = (
                session.execute(select(JobArtifact.rel_path).where(JobArtifact.job_id == job.id))
                .scalars()
                .all()
            )
            data["artifacts"] = sorted(
                a for a in (set(disk_artifacts) | set(db_artifacts)) if a != "usage.json"
            )
            return data

    @app.get("/api/jobs/{project_slug}/{job_key}/usage")
    def get_job_usage(project_slug: str, job_key: str) -> dict[str, Any]:
        with session_factory() as session:
            job, proj = _load_job_and_project(session, project_slug, job_key)
            usage_rows = (
                session.execute(
                    select(JobTokenUsage)
                    .where(JobTokenUsage.job_id == job.id)
                    .order_by(JobTokenUsage.round, JobTokenUsage.role, JobTokenUsage.model)
                )
                .scalars()
                .all()
            )
            return {"project": proj.slug, "job_id": job.job_key, **summarize_job_usage_detail(usage_rows)}

    @app.post("/api/jobs/{project_slug}/{job_key}/usage/sync")
    def sync_job_usage(project_slug: str, job_key: str, request: Request) -> dict[str, Any]:
        _enforce_local_mutation(request, active_csrf_token)
        with session_factory() as session:
            job, proj = _load_job_and_project(session, project_slug, job_key)
            root = Path(proj.root_path)
        collect_for_job(root, job_key)
        with session_factory() as session:
            job, proj = _load_job_and_project(session, project_slug, job_key)
            ingest_project(session, proj)
            session.commit()
            usage_rows = (
                session.execute(
                    select(JobTokenUsage)
                    .where(JobTokenUsage.job_id == job.id)
                    .order_by(JobTokenUsage.round, JobTokenUsage.role, JobTokenUsage.model)
                )
                .scalars()
                .all()
            )
            res = {"project": proj.slug, "job_id": job.job_key, **summarize_job_usage_detail(usage_rows)}
        broadcast("board.updated", {"project": project_slug, "job_id": job_key, "usage_synced": True})
        return res

    @app.get("/api/jobs/{project_slug}/{job_key}/artifacts/{artifact_path:path}")
    def read_job_artifact(project_slug: str, job_key: str, artifact_path: str) -> dict[str, Any]:
        clean_rel = _validate_artifact_rel_path(artifact_path)
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail="Project not found")
            target = _try_disk_artifact_path(Path(proj.root_path), job_key, clean_rel)
            if target is not None:
                content = target.read_text(encoding="utf-8", errors="replace")
                stat = target.stat()
                return {
                    "path": clean_rel,
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                    "content": content,
                    "source": "disk",
                    "truncated": False,
                }
            row = session.execute(
                select(JobArtifact)
                .join(Job, JobArtifact.job_id == Job.id)
                .where(Job.project_id == proj.id, Job.job_key == job_key, JobArtifact.rel_path == clean_rel)
            ).scalar_one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="Artifact not found")
            return {
                "path": row.rel_path,
                "size": row.size_bytes,
                "mtime": row.mtime,
                "content": row.content,
                "source": "db",
                "truncated": bool(row.truncated),
            }

    @app.get("/api/jobs/{project_slug}/{job_key}/logs/stream")
    async def stream_job_log(
        project_slug: str,
        job_key: str,
        file: str = Query(default="verify.log"),
    ) -> StreamingResponse:
        clean_file = _validate_artifact_rel_path(file)
        db_fallback: dict[str, Any] | None = None
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail="Project not found")
            root = Path(proj.root_path)
            row = session.execute(
                select(JobArtifact)
                .join(Job, JobArtifact.job_id == Job.id)
                .where(Job.project_id == proj.id, Job.job_key == job_key, JobArtifact.rel_path == clean_file)
            ).scalar_one_or_none()
            if row is not None:
                db_fallback = {
                    "content": row.content,
                    "truncated": bool(row.truncated),
                }

        job_dir = (root / "factory" / "jobs" / job_key).resolve()
        log_path = (job_dir / clean_file).resolve()
        if not log_path.is_relative_to(job_dir):
            raise HTTPException(status_code=403, detail="Log path escapes job directory")

        async def generator():
            offset = 0
            idle_ticks = 0
            sent_db_snapshot = False
            if not log_path.exists() and db_fallback is not None:
                snap_text = db_fallback["content"]
                sent_db_snapshot = True
                yield (
                    f"event: log\ndata: {json.dumps({'file': clean_file, 'chunk': snap_text, 'offset': len(snap_text), 'source': 'db', 'truncated': db_fallback['truncated']})}\n\n"
                )
            while True:
                if log_path.exists():
                    text = log_path.read_text(encoding="utf-8", errors="replace")
                    if sent_db_snapshot:
                        # Live disk file appeared after DB snapshot: reset and stream live file
                        sent_db_snapshot = False
                        offset = 0
                    if len(text) > offset:
                        chunk = text[offset:]
                        offset = len(text)
                        idle_ticks = 0
                        yield f"event: log\ndata: {json.dumps({'file': clean_file, 'chunk': chunk, 'offset': offset, 'source': 'disk', 'truncated': False})}\n\n"
                idle_ticks += 1
                if idle_ticks % 10 == 0:
                    yield f"event: ping\ndata: {json.dumps({'exists': log_path.exists() or sent_db_snapshot})}\n\n"
                await asyncio.sleep(1.0)

        return StreamingResponse(generator(), media_type="text/event-stream")

    def _load_job_and_project(session: Any, project_slug: str, job_key: str) -> tuple[Job, Project]:
        row = session.execute(
            select(Job, Project)
            .join(Project, Job.project_id == Project.id)
            .where(Project.slug == project_slug, Job.job_key == job_key)
        ).first()
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found")
        return row[0], row[1]

    def _require_bound_pane(job: Job) -> str:
        runtime = json.loads(job.runtime_json) if job.runtime_json else None
        pane_id = str((runtime or {}).get("pane_id") or "").strip()
        if not pane_id:
            raise HTTPException(
                status_code=409,
                detail="Job is not bound to a Herdr pane yet. Bind a pane before sending commands.",
            )
        return pane_id

    @app.get("/api/jobs/{project_slug}/{job_key}/agent")
    def get_job_agent(project_slug: str, job_key: str) -> dict[str, Any]:
        with session_factory() as session:
            job, proj = _load_job_and_project(session, project_slug, job_key)
            runtime = json.loads(job.runtime_json) if job.runtime_json else None
            proj_root = Path(proj.root_path)
            wt = job.worktree

        hst = herdr_status()
        agents = hst.get("agents") or []
        resolved = resolve_agent_for_job(
            runtime=runtime,
            project_root=proj_root,
            worktree=wt,
            agents=agents,
        )
        return {
            "herdr_available": bool(hst.get("available")),
            "herdr_error": hst.get("error"),
            "runtime": runtime,
            **resolved,
            "available_agents": agents,
        }

    @app.post("/api/jobs/{project_slug}/{job_key}/agent/bind")
    def bind_job_agent(
        project_slug: str,
        job_key: str,
        body: AgentBindBody,
        request: Request,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, active_csrf_token)
        pane_id = (body.pane_id or "").strip()
        new_runtime: dict[str, Any] | None = None
        if pane_id:
            matched: dict[str, Any] | None = None
            with contextlib.suppress(HerdrError):
                matched = next((a for a in list_agents(use_cache=False) if a["pane_id"] == pane_id), None)
            new_runtime = {
                "kind": "herdr",
                "session": "",
                "workspace_id": (matched or {}).get("workspace_id", ""),
                "tab_id": (matched or {}).get("tab_id", ""),
                "pane_id": pane_id,
                "agent_name": (matched or {}).get("name"),
                "updated_at": utc_now_iso(),
            }

        with session_factory() as session:
            job, proj = _load_job_and_project(session, project_slug, job_key)
            res = update_repo_job_runtime(session, proj, job_key, new_runtime)
            stage = job.stage
            rnd = job.round
            session.commit()

        if pane_id:
            report_job_metadata(pane_id, project_slug=project_slug, job_id=job_key, stage=stage, round_num=rnd)
        broadcast("board.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.get("/api/jobs/{project_slug}/{job_key}/agent/stream")
    async def stream_job_agent_output(
        project_slug: str,
        job_key: str,
        lines: int = Query(default=150, ge=20, le=500),
    ) -> StreamingResponse:
        with session_factory() as session:
            job, _proj = _load_job_and_project(session, project_slug, job_key)
            pane_id = _require_bound_pane(job)

        async def generator():
            last_hash = ""
            idle_ticks = 0
            while True:
                try:
                    snap = await asyncio.to_thread(read_agent_output, pane_id, lines=lines)
                    text = snap.get("text", "")
                    h = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
                    if h != last_hash:
                        last_hash = h
                        idle_ticks = 0
                        yield f"event: output\ndata: {json.dumps({'pane_id': pane_id, 'text': text, 'truncated': snap.get('truncated', False)})}\n\n"
                except HerdrError as exc:
                    yield f"event: error\ndata: {json.dumps({'code': exc.code, 'detail': str(exc)})}\n\n"
                idle_ticks += 1
                if idle_ticks % 8 == 0:
                    yield f"event: ping\ndata: {json.dumps({'pane_id': pane_id})}\n\n"
                await asyncio.sleep(1.5)

        return StreamingResponse(generator(), media_type="text/event-stream")

    @app.post("/api/jobs/{project_slug}/{job_key}/agent/prompt")
    def prompt_job_agent(
        project_slug: str,
        job_key: str,
        body: AgentPromptBody,
        request: Request,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, active_csrf_token)
        with session_factory() as session:
            job, proj = _load_job_and_project(session, project_slug, job_key)
            pane_id = _require_bound_pane(job)
            try:
                res = send_prompt(pane_id, body.text, force=body.force)
            except HerdrError as exc:
                raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
            record_repo_agent_event(
                session,
                proj,
                job_key,
                "agent.prompted",
                {"pane_id": pane_id, "preview": body.text.strip()[:120], "force": body.force},
            )
            session.commit()
        broadcast("runtime.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.post("/api/jobs/{project_slug}/{job_key}/agent/keys")
    def send_keys_job_agent(
        project_slug: str,
        job_key: str,
        body: AgentKeysBody,
        request: Request,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, active_csrf_token)
        with session_factory() as session:
            job, proj = _load_job_and_project(session, project_slug, job_key)
            pane_id = _require_bound_pane(job)
            try:
                res = send_keys(pane_id, body.keys)
            except HerdrError as exc:
                raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
            record_repo_agent_event(
                session,
                proj,
                job_key,
                "agent.keys_sent",
                {"pane_id": pane_id, "keys": res["keys"]},
            )
            session.commit()
        broadcast("runtime.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.post("/api/jobs/{project_slug}/{job_key}/agent/focus")
    def focus_job_agent(
        project_slug: str,
        job_key: str,
        request: Request,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, active_csrf_token)
        with session_factory() as session:
            job, proj = _load_job_and_project(session, project_slug, job_key)
            pane_id = _require_bound_pane(job)
            try:
                res = focus_agent(pane_id)
            except HerdrError as exc:
                raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
            record_repo_agent_event(session, proj, job_key, "agent.focused", {"pane_id": pane_id})
            session.commit()
        return res

    @app.get("/api/checks")
    def list_checks(
        project: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
        status: str = Query(default="open"),
    ) -> dict[str, Any]:
        with session_factory() as session:
            statuses = ("open", "failed", "verified") if status == "all" else ("open", "failed")
            stmt = (
                select(JobCheck, Job, Project)
                .join(Job, JobCheck.job_id == Job.id)
                .join(Project, Job.project_id == Project.id)
                .where(JobCheck.status.in_(statuses))
            )
            if project and project != "all":
                stmt = stmt.where(Project.slug == project)
            excluded = _parse_csv_slugs(exclude)
            if excluded:
                stmt = stmt.where(Project.slug.notin_(excluded))
            rows = session.execute(stmt.order_by(Project.slug, Job.job_key, JobCheck.id)).all()
            return {
                "checks": [
                    {
                        "project": p.slug,
                        "project_name": p.name,
                        "job_id": j.job_key,
                        "job_title": j.title,
                        "stage": j.stage,
                        "pr": j.pr_url,
                        "ac": c.ac,
                        "text": c.text,
                        "how": c.how,
                        "status": c.status,
                        "date": c.verified_date,
                        "note": c.note,
                    }
                    for c, j, p in rows
                ]
            }

    @app.post("/api/checks/{project_slug}/{job_key}/{ac}/verify")
    def api_verify_check(
        project_slug: str,
        job_key: str,
        ac: str,
        body: CheckNoteBody | None = None,
    ) -> dict[str, Any]:
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail="Project not found")
            try:
                res = mutate_repo_check(session, proj, job_key, ac, "verified", note=body.note if body else None)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            session.commit()
        broadcast("board.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.post("/api/checks/{project_slug}/{job_key}/{ac}/fail")
    def api_fail_check(
        project_slug: str,
        job_key: str,
        ac: str,
        body: CheckNoteBody | None = None,
    ) -> dict[str, Any]:
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail="Project not found")
            try:
                res = mutate_repo_check(session, proj, job_key, ac, "failed", note=body.note if body else None)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            session.commit()
        broadcast("board.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.post("/api/checks/{project_slug}/{job_key}/verify-all")
    def api_verify_all_checks(
        project_slug: str,
        job_key: str,
        body: CheckNoteBody | None = None,
    ) -> dict[str, Any]:
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail="Project not found")
            try:
                res = verify_all_repo_checks(session, proj, job_key, note=body.note if body else None)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            session.commit()
        broadcast("board.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.get("/api/stats")
    def api_stats(
        project: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
    ) -> dict[str, Any]:
        with session_factory() as session:
            excluded = _parse_csv_slugs(exclude)
            stmt = select(Job, Project).join(Project, Job.project_id == Project.id)
            if project and project != "all":
                stmt = stmt.where(Project.slug == project)
            if excluded:
                stmt = stmt.where(Project.slug.notin_(excluded))
            rows = session.execute(stmt).all()

            ev_stmt = select(Event).join(Project, Event.project_id == Project.id)
            if project and project != "all":
                ev_stmt = ev_stmt.where(Project.slug == project)
            if excluded:
                ev_stmt = ev_stmt.where(Project.slug.notin_(excluded))
            events = session.execute(ev_stmt).scalars().all()

            trigger_counts: Counter[str] = Counter()
            for ev in events:
                if ev.event == "risk_gate.decided":
                    data = json.loads(ev.data_json)
                    for trig in data.get("triggers") or []:
                        label = str(trig).split(":", 1)[0].strip()
                        trigger_counts[label] += 1

            total_jobs = len(rows)
            merged_jobs = sum(1 for j, _ in rows if j.stage == "merged")
            first_round_pass = sum(1 for j, _ in rows if j.stage == "merged" and j.round == 1)
            active_vals = [j.active_seconds for j, _ in rows if j.active_seconds is not None]
            verify_vals = [j.verify_duration_s for j, _ in rows if j.verify_duration_s is not None]
            escalated_jobs = sum(1 for j, _ in rows if j.decision == "ESCALATE")

            checks_stmt = (
                select(JobCheck.id)
                .join(Job, JobCheck.job_id == Job.id)
                .join(Project, Job.project_id == Project.id)
                .where(JobCheck.status.in_(("open", "failed")))
            )
            if project and project != "all":
                checks_stmt = checks_stmt.where(Project.slug == project)
            if excluded:
                checks_stmt = checks_stmt.where(Project.slug.notin_(excluded))
            open_checks_total = len(session.execute(checks_stmt).scalars().all())

            by_project: dict[str, dict[str, Any]] = {}
            for j, p in rows:
                bucket = by_project.setdefault(
                    p.slug,
                    {
                        "slug": p.slug,
                        "name": p.name,
                        "stack": p.stack,
                        "total": 0,
                        "merged": 0,
                        "first_round_pass": 0,
                        "escalated": 0,
                        "active_vals": [],
                        "verify_vals": [],
                    },
                )
                bucket["total"] += 1
                if j.stage == "merged":
                    bucket["merged"] += 1
                    if j.round == 1:
                        bucket["first_round_pass"] += 1
                if j.decision == "ESCALATE":
                    bucket["escalated"] += 1
                if j.active_seconds is not None:
                    bucket["active_vals"].append(j.active_seconds)
                if j.verify_duration_s is not None:
                    bucket["verify_vals"].append(j.verify_duration_s)

            usage_stats = aggregate_usage_stats(session, project=project, exclude=excluded)
            proj_usage_map = usage_stats.get("by_project") or {}

            project_breakdown = [
                {
                    "slug": b["slug"],
                    "name": b["name"],
                    "stack": b["stack"],
                    "total": b["total"],
                    "merged": b["merged"],
                    "first_round_rate": round((b["first_round_pass"] / b["merged"]) * 100, 1) if b["merged"] else 0.0,
                    "escalated": b["escalated"],
                    "avg_active_seconds": int(sum(b["active_vals"]) / len(b["active_vals"])) if b["active_vals"] else None,
                    "avg_verify_seconds": int(sum(b["verify_vals"]) / len(b["verify_vals"])) if b["verify_vals"] else None,
                    "tracked_usage_jobs": int((proj_usage_map.get(b["slug"]) or {}).get("tracked_jobs", 0)),
                    "total_tokens": int((proj_usage_map.get(b["slug"]) or {}).get("total_tokens", 0)),
                    "estimated_cost_usd": float((proj_usage_map.get(b["slug"]) or {}).get("estimated_cost_usd", 0.0)),
                }
                for b in sorted(by_project.values(), key=lambda x: x["slug"])
            ]

            return {
                "total_jobs": total_jobs,
                "merged_jobs": merged_jobs,
                "first_round_pass_rate": round((first_round_pass / merged_jobs) * 100, 1) if merged_jobs else 0.0,
                "avg_active_seconds": int(sum(active_vals) / len(active_vals)) if active_vals else None,
                "avg_verify_seconds": int(sum(verify_vals) / len(verify_vals)) if verify_vals else None,
                "escalated_jobs": escalated_jobs,
                "open_checks": open_checks_total,
                "usage": usage_stats,
                "by_project": project_breakdown,
                "escalation_triggers": [
                    {"trigger": k, "count": v} for k, v in trigger_counts.most_common(10)
                ],
            }

    @app.get("/api/events/stream")
    async def stream_board_events() -> StreamingResponse:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=50)
        subscribers.add(q)

        async def generator():
            try:
                yield f"event: ready\ndata: {json.dumps({'ok': True})}\n\n"
                while True:
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield msg
                    except TimeoutError:
                        yield f"event: ping\ndata: {json.dumps({'ok': True})}\n\n"
            finally:
                subscribers.discard(q)

        return StreamingResponse(generator(), media_type="text/event-stream")

    web_dist = _resolve_web_dist()
    if web_dist is not None:
        assets_dir = web_dist / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}")
        def serve_spa(full_path: str):
            if full_path.startswith("api/"):
                return JSONResponse({"detail": "Not found"}, status_code=404)
            target = (web_dist / full_path).resolve()
            if full_path and target.is_relative_to(web_dist) and target.is_file():
                return FileResponse(target)
            index_file = web_dist / "index.html"
            if index_file.exists():
                html = index_file.read_text(encoding="utf-8")
                meta_tag = f'<meta name="factory-csrf" content="{active_csrf_token}" />'
                if "</head>" in html:
                    html = html.replace("</head>", f"    {meta_tag}\n  </head>", 1)
                return HTMLResponse(html, headers={"Cache-Control": "no-store"})
            return JSONResponse({"detail": "Dashboard assets not built"}, status_code=404)

    return app
