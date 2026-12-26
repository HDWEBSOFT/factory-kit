"""FastAPI application factory, lifespan watchers, and static React SPA serving."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from factory_kit import __version__
from factory_kit.db.session import create_db_engine, init_db, make_session_factory
from factory_kit.ingest import ingest_all
from factory_kit.server.routes_agents import register_agent_routes
from factory_kit.server.routes_jobs import register_job_routes
from factory_kit.server.routes_projects import register_project_routes
from factory_kit.server.security import _resolve_web_dist
from factory_kit.server.watchers import ServerContext


def create_app(
    database_url: str | None = None,
    watch: bool = True,
    csrf_token: str | None = None,
) -> FastAPI:
    engine = create_db_engine(database_url)
    session_factory = make_session_factory(engine)
    active_csrf_token = csrf_token or secrets.token_urlsafe(32)
    ctx = ServerContext(session_factory=session_factory, csrf_token=active_csrf_token)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(engine)
        watcher_task: asyncio.Task[None] | None = None
        runtime_task: asyncio.Task[None] | None = None
        if watch:
            # Non-blocking startup so /api/health responds immediately while ingesting in background
            watcher_task = asyncio.create_task(ctx.initial_ingest_and_watch())
            runtime_task = asyncio.create_task(ctx.runtime_watch_loop())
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

    register_project_routes(app, ctx)
    register_job_routes(app, ctx)
    register_agent_routes(app, ctx)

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
