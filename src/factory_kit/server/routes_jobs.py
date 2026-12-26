"""Jobs, usage, artifacts, log streams, checks, stats, and board SSE routes."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from factory_kit.db.models import Event, Job, JobArtifact, JobCheck, JobReview, JobTokenUsage, Project, TrackerLink
from factory_kit.ingest import ingest_project, mutate_repo_check, verify_all_repo_checks
from factory_kit.server.schemas import CheckNoteBody
from factory_kit.server.security import _enforce_local_mutation
from factory_kit.server.serializers import (
    _list_job_artifacts,
    _parse_csv_slugs,
    _serialize_job,
    _try_disk_artifact_path,
    _validate_artifact_rel_path,
)
from factory_kit.server.watchers import ServerContext
from factory_kit.token_usage.queries import aggregate_usage_stats, summarize_job_usage_detail
from factory_kit.token_usage.store import collect_for_job
from factory_kit.tracker_sync import get_project_tracker_status


def register_job_routes(app: FastAPI, ctx: ServerContext) -> None:
    @app.get("/api/jobs")
    def list_jobs(
        project: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
        stage: str | None = Query(default=None),
        decision: str | None = Query(default=None),
        q: str | None = Query(default=None),
    ) -> dict[str, Any]:
        with ctx.session_factory() as session:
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
        with ctx.session_factory() as session:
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
        with ctx.session_factory() as session:
            job, proj = ctx.load_job_and_project(session, project_slug, job_key)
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
        _enforce_local_mutation(request, ctx.csrf_token)
        with ctx.session_factory() as session:
            job, proj = ctx.load_job_and_project(session, project_slug, job_key)
            root = Path(proj.root_path)
        collect_for_job(root, job_key)
        with ctx.session_factory() as session:
            job, proj = ctx.load_job_and_project(session, project_slug, job_key)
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
        ctx.broadcast("board.updated", {"project": project_slug, "job_id": job_key, "usage_synced": True})
        return res

    @app.get("/api/jobs/{project_slug}/{job_key}/artifacts/{artifact_path:path}")
    def read_job_artifact(project_slug: str, job_key: str, artifact_path: str) -> dict[str, Any]:
        clean_rel = _validate_artifact_rel_path(artifact_path)
        with ctx.session_factory() as session:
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
        with ctx.session_factory() as session:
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

    @app.get("/api/checks")
    def list_checks(
        project: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
        status: str = Query(default="open"),
    ) -> dict[str, Any]:
        with ctx.session_factory() as session:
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
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail="Project not found")
            try:
                res = mutate_repo_check(session, proj, job_key, ac, "verified", note=body.note if body else None)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            session.commit()
        ctx.broadcast("board.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.post("/api/checks/{project_slug}/{job_key}/{ac}/fail")
    def api_fail_check(
        project_slug: str,
        job_key: str,
        ac: str,
        body: CheckNoteBody | None = None,
    ) -> dict[str, Any]:
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail="Project not found")
            try:
                res = mutate_repo_check(session, proj, job_key, ac, "failed", note=body.note if body else None)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            session.commit()
        ctx.broadcast("board.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.post("/api/checks/{project_slug}/{job_key}/verify-all")
    def api_verify_all_checks(
        project_slug: str,
        job_key: str,
        body: CheckNoteBody | None = None,
    ) -> dict[str, Any]:
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == project_slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail="Project not found")
            try:
                res = verify_all_repo_checks(session, proj, job_key, note=body.note if body else None)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            session.commit()
        ctx.broadcast("board.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.get("/api/stats")
    def api_stats(
        project: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
    ) -> dict[str, Any]:
        with ctx.session_factory() as session:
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
        ctx.subscribers.add(q)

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
                ctx.subscribers.discard(q)

        return StreamingResponse(generator(), media_type="text/event-stream")
