"""FastAPI backend + SSE live streams + static React SPA serving."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select

from factory_kit import __version__
from factory_kit.adapters.forge import sync_project
from factory_kit.db.models import Event, Job, JobCheck, JobReview, Project
from factory_kit.db.session import create_db_engine, init_db, make_session_factory
from factory_kit.ingest import (
    ingest_all,
    ingest_project,
    mutate_repo_check,
    sync_projects_from_config,
    verify_all_repo_checks,
)


class CheckNoteBody(BaseModel):
    note: str | None = None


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


def _serialize_job(job: Job, project: Project, checks: list[JobCheck] | None = None) -> dict[str, Any]:
    job_checks = checks if checks is not None else list(job.checks)
    open_checks = sum(1 for c in job_checks if c.status in ("open", "failed"))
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


def _safe_artifact_path(project_root: Path, job_key: str, rel_path: str) -> Path:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise HTTPException(status_code=400, detail="Invalid artifact path")
    job_dir = (project_root / "factory" / "jobs" / job_key).resolve()
    candidate = (job_dir / rel_path).resolve()
    if not candidate.is_relative_to(job_dir):
        raise HTTPException(status_code=403, detail="Artifact path escapes job directory")
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Artifact not found")
    return candidate


def _parse_csv_slugs(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def create_app(database_url: str | None = None, watch: bool = True) -> FastAPI:
    engine = create_db_engine(database_url)
    session_factory = make_session_factory(engine)
    subscribers: set[asyncio.Queue[str]] = set()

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

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(engine)
        with session_factory() as session:
            ingest_all(session)
            session.commit()
        watcher_task: asyncio.Task[None] | None = None
        if watch:
            watcher_task = asyncio.create_task(_watch_loop())
        try:
            yield
        finally:
            if watcher_task is not None:
                watcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher_task

    app = FastAPI(title="Factory Kit", version=__version__, lifespan=lifespan)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__}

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
                out.append(
                    {
                        "slug": p.slug,
                        "name": p.name,
                        "root_path": p.root_path,
                        "stack": p.stack,
                        "forge": p.forge,
                        "base_branch": p.base_branch,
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
            if job_ids:
                all_checks = session.execute(select(JobCheck).where(JobCheck.job_id.in_(job_ids))).scalars().all()
                for c in all_checks:
                    checks_by_job.setdefault(c.job_id, []).append(c)

            needle = (q or "").strip().lower()
            out: list[dict[str, Any]] = []
            for j, p in rows:
                if needle:
                    hay = f"{p.slug} {j.job_key} {j.title} {j.idea_slug or ''} {j.note}".lower()
                    if needle not in hay:
                        continue
                out.append(_serialize_job(j, p, checks=checks_by_job.get(j.id, [])))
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
            data = _serialize_job(job, proj, checks=checks)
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
            data["artifacts"] = _list_job_artifacts(Path(proj.root_path), job.job_key)
            return data

    @app.get("/api/jobs/{project_slug}/{job_key}/artifacts/{artifact_path:path}")
    def read_job_artifact(project_slug: str, job_key: str, artifact_path: str) -> dict[str, Any]:
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail="Project not found")
            target = _safe_artifact_path(Path(proj.root_path), job_key, artifact_path)
            content = target.read_text(encoding="utf-8", errors="replace")
            stat = target.stat()
            return {
                "path": artifact_path,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
                "content": content,
            }

    @app.get("/api/jobs/{project_slug}/{job_key}/logs/stream")
    async def stream_job_log(
        project_slug: str,
        job_key: str,
        file: str = Query(default="verify.log"),
    ) -> StreamingResponse:
        with session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail="Project not found")
            root = Path(proj.root_path)

        if not file or file.startswith("/") or ".." in file or "\\" in file:
            raise HTTPException(status_code=400, detail="Invalid log filename")
        job_dir = (root / "factory" / "jobs" / job_key).resolve()
        log_path = (job_dir / file).resolve()
        if not log_path.is_relative_to(job_dir):
            raise HTTPException(status_code=403, detail="Log path escapes job directory")

        async def generator():
            offset = 0
            idle_ticks = 0
            while True:
                if log_path.exists():
                    text = log_path.read_text(encoding="utf-8", errors="replace")
                    if len(text) > offset:
                        chunk = text[offset:]
                        offset = len(text)
                        idle_ticks = 0
                        yield f"event: log\ndata: {json.dumps({'file': file, 'chunk': chunk, 'offset': offset})}\n\n"
                idle_ticks += 1
                if idle_ticks % 10 == 0:
                    yield f"event: ping\ndata: {json.dumps({'exists': log_path.exists()})}\n\n"
                await asyncio.sleep(1.0)

        return StreamingResponse(generator(), media_type="text/event-stream")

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
                return FileResponse(index_file)
            return JSONResponse({"detail": "Dashboard assets not built"}, status_code=404)

    return app
