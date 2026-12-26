"""Shared server context, SSE broadcast hub, runtime snapshots, and background watchers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from factory_kit.adapters.herdr import herdr_status
from factory_kit.config import get_machines_config, load_remote_config
from factory_kit.db.models import Job, Project
from factory_kit.ingest import ingest_all
from factory_kit.remote import inspect_all_machines
from factory_kit.server.security import _server_attr
from factory_kit.verify_queue import get_verify_queue_state


@dataclass
class ServerContext:
    session_factory: Any
    csrf_token: str
    subscribers: set[asyncio.Queue[str]] = field(default_factory=set)
    machines_cache: dict[str, Any] = field(default_factory=lambda: {"ts": 0.0, "data": None})
    machines_cache_ttl_s: float = 5.0

    def broadcast(self, event_name: str, payload: dict[str, Any]) -> None:
        msg = f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"
        for q in list(self.subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(msg)

    def load_job_and_project(self, session: Any, project_slug: str, job_key: str) -> tuple[Job, Project]:
        row = session.execute(
            select(Job, Project)
            .join(Project, Job.project_id == Project.id)
            .where(Project.slug == project_slug, Job.job_key == job_key)
        ).first()
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found")
        return row[0], row[1]

    def require_bound_pane(self, job: Job) -> str:
        runtime = json.loads(job.runtime_json) if job.runtime_json else None
        pane_id = str((runtime or {}).get("pane_id") or "").strip()
        if not pane_id:
            raise HTTPException(
                status_code=409,
                detail="Job is not bound to a Herdr pane yet. Bind a pane before sending commands.",
            )
        return pane_id

    def collect_machines_snapshot(self, *, use_cache: bool = True) -> dict[str, Any]:
        now_m = time.monotonic()
        if (
            use_cache
            and self.machines_cache["data"] is not None
            and (now_m - float(self.machines_cache["ts"])) < self.machines_cache_ttl_s
        ):
            return self.machines_cache["data"]

        base = inspect_all_machines(None)
        by_id: dict[str, dict[str, Any]] = {}
        for row in base.get("machines") or []:
            mid = str(row["id"])
            by_id[mid] = {
                **row,
                "projects": [],
                "verify_queue": get_verify_queue_state(machine=mid),
            }

        with self.session_factory() as session:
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
        self.machines_cache["ts"] = now_m
        self.machines_cache["data"] = payload
        return payload

    def collect_combined_verify_queue(self) -> dict[str, Any]:
        local_q = get_verify_queue_state()
        remote_queues: dict[str, dict[str, Any]] = {}
        seen_ids: set[str] = set(get_machines_config().keys())
        with self.session_factory() as session:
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

    async def watch_loop(self) -> None:
        try:
            from watchfiles import awatch
        except ImportError:
            return

        while True:
            watch_dirs: list[Path] = []
            with self.session_factory() as session:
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
                    with self.session_factory() as session:
                        sync_res = ingest_all(session)
                        session.commit()
                    self.broadcast("board.updated", {"changed": changed_paths[:5], "ingested": sync_res})
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(2)

    async def runtime_watch_loop(self) -> None:
        last_digest = ""
        while True:
            await asyncio.sleep(3.0)
            if not self.subscribers:
                continue
            try:
                get_herdr_status = _server_attr("herdr_status", herdr_status)
                herdr = await asyncio.to_thread(get_herdr_status)
                queue = await asyncio.to_thread(self.collect_combined_verify_queue)
                machines_snap = await asyncio.to_thread(self.collect_machines_snapshot)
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
                    self.broadcast("runtime.updated", summary)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(2.0)

    async def initial_ingest_and_watch(self) -> None:
        def _run_initial_ingest() -> list[dict[str, Any]]:
            with self.session_factory() as session:
                res = ingest_all(session)
                session.commit()
                return res

        with contextlib.suppress(Exception):
            sync_res = await asyncio.to_thread(_run_initial_ingest)
            self.broadcast("board.updated", {"initial_ingest": True, "ingested": sync_res})
        await self.watch_loop()
