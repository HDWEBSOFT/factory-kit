"""Job lifecycle mutations: init, transition, review verdicts, round close, and DB sync."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlalchemy import select

from factory_kit.adapters.herdr import (
    TERMINAL_STAGES,
    clear_job_metadata,
    current_herdr_context,
    notify_stage_transition,
    report_job_metadata,
)
from factory_kit.config import detect_project, utc_now_iso
from factory_kit.db.models import Project
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import (
    RepoBoardStore,
    atomic_write_text,
    ingest_project,
    set_stage,
    sync_projects_from_config,
)
from factory_kit.tracker_sync import maybe_auto_sync_job

VALID_STAGES = (
    "spec",
    "spec-review",
    "build",
    "review",
    "approve",
    "merged",
    "pr-open",
    "needs-human",
    "failed",
)

VALID_VERDICTS = ("pending", "PASS", "CHANGES", "SKIP")


def resolve_repo_root(explicit_root: str | None = None, cwd: Path | None = None) -> Path:
    if explicit_root:
        return Path(explicit_root).expanduser().resolve()
    cur = (cwd or Path.cwd()).resolve()
    for parent in (cur, *cur.parents):
        if (parent / "factory" / "config.json").exists() or (parent / "factory" / "board.json").exists():
            return parent
        if (parent / ".git").exists():
            return parent
    return cur


def _load_store(root: Path, project_slug: str | None = None) -> RepoBoardStore:
    slug = project_slug
    if not slug:
        slug = detect_project(root)["slug"]
    return RepoBoardStore(root, project_slug=slug)


def sync_repo_to_db(root: Path) -> None:
    """Best-effort re-ingest of root's board.json/events.jsonl if registered in ~/.factory-kit."""
    try:
        resolved = str(root.resolve())
        engine = create_db_engine()
        init_db(engine)
        with session_scope(engine) as session:
            sync_projects_from_config(session)
            proj = session.execute(select(Project).where(Project.root_path == resolved)).scalar_one_or_none()
            if proj is not None:
                ingest_project(session, proj)
    except Exception:
        # Repo-local CLI calls must still succeed even if DB is locked or unconfigured
        pass


def workflow_init_job(
    root: Path,
    slug: str,
    title: str,
    idea_slug: str | None = None,
    idea_n: int | None = None,
    idea_m: int | None = None,
    feature_file: str | None = None,
    feature: str | None = None,
    ui: bool = False,
    profile: str | None = None,
    route_overrides: dict[str, str] | None = None,
    sync_db: bool = True,
) -> dict[str, Any]:
    clean_slug = re.sub(r"[^a-z0-9-]+", "-", slug.strip().lower()).strip("-")
    if not clean_slug:
        raise ValueError("Slug must contain alphanumeric characters")

    store = _load_store(root)
    num = store.next_job_number()
    job_id = f"{num:03d}-{clean_slug}"
    job_dir = store.factory_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    feature_text: str | None = None
    if feature_file:
        feature_text = Path(feature_file).read_text(encoding="utf-8")
    elif feature is not None:
        feature_text = feature
    if feature_text is not None:
        atomic_write_text(job_dir / "feature.md", feature_text.rstrip() + "\n")

    idea = None
    if idea_slug:
        if idea_n is None or idea_m is None:
            raise ValueError("--idea-slug requires --idea-n and --idea-m")
        idea = {"slug": idea_slug, "n": idea_n, "m": idea_m}

    now = utc_now_iso()
    herdr_ctx = current_herdr_context()
    job = {
        "project": store.project_name,
        "id": job_id,
        "title": title,
        "branch": f"factory/{job_id}",
        "worktree": f".worktrees/{job_id}",
        "stage": "spec",
        "round": 0,
        "ui": bool(ui),
        "reviews": {},
        "history": [],
        "idea": idea,
        "decision": None,
        "draft_pr": False,
        "note": "",
        "runtime": herdr_ctx,
        "started_at": now,
        "stage_entered_at": now,
        "stage_durations": {},
        "skipped_gates": [],
        "updated": now,
        "checks": [],
    }
    store.create_job(job)
    route_plan: dict[str, Any] | None = None
    if profile or route_overrides:
        from factory_kit.dispatch import plan_route

        route_plan = plan_route(
            root,
            job_id,
            profile=profile,
            route_overrides=route_overrides,
            save=True,
        )
    if herdr_ctx and herdr_ctx.get("pane_id"):
        report_job_metadata(
            str(herdr_ctx["pane_id"]),
            project_slug=store.project_name,
            job_id=job_id,
            stage="spec",
            round_num=0,
        )
    if sync_db:
        sync_repo_to_db(root)
    out: dict[str, Any] = {
        "id": job_id,
        "job_dir": str(job_dir),
        "branch": job["branch"],
        "worktree": job["worktree"],
    }
    if route_plan is not None:
        out["profile"] = route_plan["profile"]
        out["routes"] = route_plan["routes"]
    return out


def workflow_transition(
    root: Path,
    job_id: str,
    stage: str,
    round_num: int | None = None,
    decision: str | None = None,
    pr: str | None = None,
    draft_pr: bool | None = None,
    note: str | None = None,
    clear_note: bool = False,
    skip_gate: str | None = None,
) -> dict[str, Any]:
    if stage not in VALID_STAGES:
        raise ValueError(f"Invalid stage '{stage}'. Valid: {', '.join(VALID_STAGES)}")

    store = _load_store(root)
    now_iso = utc_now_iso()
    old_stage_holder: list[str | None] = []
    herdr_ctx = current_herdr_context()

    def mutate(job: dict[str, Any]) -> dict[str, Any]:
        old_stage, _ = set_stage(job, stage, now_iso)
        old_stage_holder.append(old_stage)
        if round_num is not None:
            job["round"] = round_num
        if decision is not None:
            job["decision"] = None if decision.lower() == "null" else decision
        if pr is not None:
            job["pr"] = pr
        if draft_pr is not None:
            job["draft_pr"] = draft_pr
        if clear_note:
            job["note"] = ""
        elif note is not None:
            job["note"] = note
        if skip_gate:
            skipped = job.setdefault("skipped_gates", [])
            if skip_gate not in skipped:
                skipped.append(skip_gate)
        if herdr_ctx:
            existing_rt = dict(job.get("runtime") or {}) if isinstance(job.get("runtime"), dict) else {}
            existing_rt.update(herdr_ctx)
            job["runtime"] = existing_rt
        job["updated"] = now_iso
        return job

    updated = store.update_job(job_id, mutate)
    old_stage = old_stage_holder[0] if old_stage_holder else None
    if old_stage != stage:
        store.emit_event(
            job_id,
            "stage.changed",
            {"from": old_stage, "to": stage, "round": updated.get("round"), "skip_gate": skip_gate},
        )
    else:
        store.emit_event(
            job_id,
            "job.updated",
            {"stage": stage, "round": updated.get("round"), "skip_gate": skip_gate},
        )

    runtime_info = updated.get("runtime") if isinstance(updated.get("runtime"), dict) else None
    pane_id = str((runtime_info or {}).get("pane_id") or "")
    if pane_id:
        if stage in TERMINAL_STAGES:
            clear_job_metadata(pane_id)
        else:
            report_job_metadata(
                pane_id,
                project_slug=store.project_name,
                job_id=job_id,
                stage=stage,
                round_num=int(updated.get("round") or 0),
            )
    notify_stage_transition(
        store.project_name,
        job_id,
        old_stage,
        stage,
        title=str(updated.get("title") or ""),
        note=str(updated.get("note") or ""),
        pr_url=updated.get("pr"),
    )
    if stage in ("spec-review", "review", "pr-open", "merged"):
        try:
            from factory_kit.token_usage.store import collect_for_job

            collect_for_job(root, job_id)
        except Exception:
            pass
    sync_repo_to_db(root)
    maybe_auto_sync_job(root, job_id, stage)

    out: dict[str, Any] = {
        "id": updated["id"],
        "stage": updated["stage"],
        "round": updated.get("round"),
        "updated": updated["updated"],
    }
    if stage == "pr-open" and not updated.get("pr"):
        out["warning"] = "Transitioned to pr-open without a --pr URL; pass --pr <url> so /factory sync can track PR status."
    return out


def workflow_set_review(root: Path, job_id: str, reviewer: str, verdict: str) -> dict[str, Any]:
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"Invalid verdict '{verdict}'. Valid: {', '.join(VALID_VERDICTS)}")
    store = _load_store(root)

    def mutate(job: dict[str, Any]) -> dict[str, Any]:
        reviews = job.setdefault("reviews", {})
        reviews[reviewer] = verdict
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_id, mutate)
    store.emit_event(job_id, "review.recorded", {"round": updated.get("round"), "reviewer": reviewer, "verdict": verdict})
    sync_repo_to_db(root)
    return {"id": updated["id"], "round": updated.get("round"), "reviews": updated["reviews"]}


def workflow_close_round(root: Path, job_id: str, head_sha: str | None = None) -> dict[str, Any]:
    store = _load_store(root)

    def mutate(job: dict[str, Any]) -> dict[str, Any]:
        rnd = int(job.get("round") or 0)
        reviews = dict(job.get("reviews") or {})
        history = list(job.get("history") or [])
        sha = head_sha or job.get("current_round_head_sha")
        entry = {"round": rnd, "reviews": reviews}
        if sha:
            entry["head_sha"] = sha
        replaced = False
        for idx, h in enumerate(history):
            if int(h.get("round", -1)) == rnd:
                history[idx] = entry
                replaced = True
                break
        if not replaced:
            history.append(entry)
        job["history"] = history
        job["updated"] = utc_now_iso()
        return job

    updated = store.update_job(job_id, mutate)
    store.emit_event(job_id, "round.closed", {"round": updated.get("round"), "reviews": updated.get("reviews")})
    try:
        from factory_kit.token_usage.store import collect_for_job

        collect_for_job(root, job_id)
    except Exception:
        pass
    sync_repo_to_db(root)
    return {"id": updated["id"], "round": updated.get("round"), "history_len": len(updated["history"])}
