"""Herdr status and local agent control API routes."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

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
from factory_kit.config import utc_now_iso
from factory_kit.db.models import Project
from factory_kit.ingest import record_repo_agent_event, update_repo_job_runtime
from factory_kit.server.schemas import AgentBindBody, AgentKeysBody, AgentPromptBody, ProjectAgentPromptBody
from factory_kit.server.security import _enforce_local_mutation, _server_attr
from factory_kit.server.watchers import ServerContext


def register_agent_routes(app: FastAPI, ctx: ServerContext) -> None:
    @app.get("/api/herdr/status")
    def api_herdr_status() -> dict[str, Any]:
        return _server_attr("herdr_status", herdr_status)()

    @app.post("/api/projects/{slug}/agent/prompt")
    def api_project_agent_prompt(
        slug: str,
        body: ProjectAgentPromptBody,
        request: Request,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, ctx.csrf_token)
        with ctx.session_factory() as session:
            proj = session.execute(select(Project).where(Project.slug == slug)).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
        pane_id = body.pane_id.strip()
        if not pane_id:
            raise HTTPException(status_code=400, detail="pane_id is required")
        try:
            res = _server_attr("send_prompt", send_prompt)(pane_id, body.text, force=body.force)
        except HerdrError as exc:
            raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
        ctx.broadcast("runtime.updated", {"project": slug, "pane_id": pane_id})
        return res

    @app.get("/api/jobs/{project_slug}/{job_key}/agent")
    def get_job_agent(project_slug: str, job_key: str) -> dict[str, Any]:
        with ctx.session_factory() as session:
            job, proj = ctx.load_job_and_project(session, project_slug, job_key)
            runtime = json.loads(job.runtime_json) if job.runtime_json else None
            proj_root = Path(proj.root_path)
            wt = job.worktree

        hst = _server_attr("herdr_status", herdr_status)()
        agents = hst.get("agents") or []
        resolved = _server_attr("resolve_agent_for_job", resolve_agent_for_job)(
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
        _enforce_local_mutation(request, ctx.csrf_token)
        pane_id = (body.pane_id or "").strip()
        new_runtime: dict[str, Any] | None = None
        if pane_id:
            matched: dict[str, Any] | None = None
            with contextlib.suppress(HerdrError):
                agents_fn = _server_attr("list_agents", list_agents)
                matched = next((a for a in agents_fn(use_cache=False) if a["pane_id"] == pane_id), None)
            new_runtime = {
                "kind": "herdr",
                "session": "",
                "workspace_id": (matched or {}).get("workspace_id", ""),
                "tab_id": (matched or {}).get("tab_id", ""),
                "pane_id": pane_id,
                "agent_name": (matched or {}).get("name"),
                "updated_at": utc_now_iso(),
            }

        with ctx.session_factory() as session:
            job, proj = ctx.load_job_and_project(session, project_slug, job_key)
            res = update_repo_job_runtime(session, proj, job_key, new_runtime)
            stage = job.stage
            rnd = job.round
            session.commit()

        if pane_id:
            _server_attr("report_job_metadata", report_job_metadata)(
                pane_id,
                project_slug=project_slug,
                job_id=job_key,
                stage=stage,
                round_num=rnd,
            )
        ctx.broadcast("board.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.get("/api/jobs/{project_slug}/{job_key}/agent/stream")
    async def stream_job_agent_output(
        project_slug: str,
        job_key: str,
        lines: int = Query(default=150, ge=20, le=500),
    ) -> StreamingResponse:
        with ctx.session_factory() as session:
            job, _proj = ctx.load_job_and_project(session, project_slug, job_key)
            pane_id = ctx.require_bound_pane(job)

        async def generator():
            last_hash = ""
            idle_ticks = 0
            while True:
                try:
                    reader = _server_attr("read_agent_output", read_agent_output)
                    snap = await asyncio.to_thread(reader, pane_id, lines=lines)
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
        _enforce_local_mutation(request, ctx.csrf_token)
        with ctx.session_factory() as session:
            job, proj = ctx.load_job_and_project(session, project_slug, job_key)
            pane_id = ctx.require_bound_pane(job)
            try:
                res = _server_attr("send_prompt", send_prompt)(pane_id, body.text, force=body.force)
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
        ctx.broadcast("runtime.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.post("/api/jobs/{project_slug}/{job_key}/agent/keys")
    def send_keys_job_agent(
        project_slug: str,
        job_key: str,
        body: AgentKeysBody,
        request: Request,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, ctx.csrf_token)
        with ctx.session_factory() as session:
            job, proj = ctx.load_job_and_project(session, project_slug, job_key)
            pane_id = ctx.require_bound_pane(job)
            try:
                res = _server_attr("send_keys", send_keys)(pane_id, body.keys)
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
        ctx.broadcast("runtime.updated", {"project": project_slug, "job_id": job_key})
        return res

    @app.post("/api/jobs/{project_slug}/{job_key}/agent/focus")
    def focus_job_agent(
        project_slug: str,
        job_key: str,
        request: Request,
    ) -> dict[str, Any]:
        _enforce_local_mutation(request, ctx.csrf_token)
        with ctx.session_factory() as session:
            job, proj = ctx.load_job_and_project(session, project_slug, job_key)
            pane_id = ctx.require_bound_pane(job)
            try:
                res = _server_attr("focus_agent", focus_agent)(pane_id)
            except HerdrError as exc:
                raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
            record_repo_agent_event(session, proj, job_key, "agent.focused", {"pane_id": pane_id})
            session.commit()
        return res
