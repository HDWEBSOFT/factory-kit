"""LLM token usage CLI commands (`factory-kit usage`, `factory-kit usage-hook`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from sqlalchemy import select

from factory_kit.cli.common import _resolve_repo_for_cli
from factory_kit.db.models import Job, JobTokenUsage, Project
from factory_kit.db.session import create_db_engine, init_db, session_scope
from factory_kit.ingest import ingest_all, ingest_project
from factory_kit.token_usage.hooks import run_usage_hook_stdin
from factory_kit.token_usage.queries import aggregate_usage_stats, summarize_job_usage_detail
from factory_kit.token_usage.remote_collect import scan_local_dispatch_usage
from factory_kit.token_usage.store import collect_for_job


def format_tokens(count: int) -> str:
    n = max(0, int(count))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def format_usd(amount: float) -> str:
    val = float(amount or 0.0)
    if val <= 0:
        return "$0.00"
    if val < 0.01:
        return f"${val:.4f}"
    return f"${val:.2f}"


def cmd_usage_hook(args: argparse.Namespace) -> int:
    return run_usage_hook_stdin(runtime=str(getattr(args, "runtime", "claude") or "claude"))


def cmd_usage_scan(args: argparse.Namespace) -> int:
    records = scan_local_dispatch_usage(
        runtime_kind=str(args.kind),
        cwd=Path(args.cwd),
        role=str(args.role),
        round_num=int(args.round or 0),
        job_id=getattr(args, "job_id", None),
        since_ts=getattr(args, "since", None),
        until_ts=getattr(args, "until", None),
    )
    print(json.dumps({"ok": True, "records": [r.to_dict() for r in records]}))
    return 0


def cmd_usage(args: argparse.Namespace) -> int:
    job_id = getattr(args, "job_id", None)
    do_sync = bool(getattr(args, "sync", False))
    do_rebuild = bool(getattr(args, "rebuild", False))
    as_json = bool(getattr(args, "json", False))

    if job_id:
        root = _resolve_repo_for_cli(args.root, args.project)
        if do_sync or do_rebuild:
            collect_for_job(root, job_id, replace=do_rebuild)
        engine = create_db_engine()
        init_db(engine)
        with session_scope(engine) as session:
            ingest_all(session)
            row = session.execute(
                select(Job, Project)
                .join(Project, Job.project_id == Project.id)
                .where(Project.root_path == str(root.resolve()), Job.job_key == job_id)
            ).first()
            if row is None:
                raise KeyError(f"Job '{job_id}' not found in {root}")
            job, proj = row
            usage_rows = (
                session.execute(
                    select(JobTokenUsage).where(JobTokenUsage.job_id == job.id).order_by(JobTokenUsage.round, JobTokenUsage.role)
                )
                .scalars()
                .all()
            )
            detail = summarize_job_usage_detail(usage_rows)
            payload: dict[str, Any] = {
                "project": proj.slug,
                "job_id": job.job_key,
                "title": job.title,
                "stage": job.stage,
                **detail,
            }

        if as_json:
            print(json.dumps(payload, indent=2))
            return 0

        print(f"LLM Usage — [{payload['project']}] {payload['job_id']} ({payload['stage']})")
        if payload["total_tokens"] == 0:
            print("  No token usage recorded yet. Run with `--sync` to scan local Claude/Codex/Pi transcripts.")
            return 0
        print(
            f"  Total: {format_tokens(payload['total_tokens'])} tokens | "
            f"Est. API-equiv: {format_usd(payload['estimated_cost_usd'])} | "
            f"Cache hit: {payload['cache_hit_rate']}% | Turns: {payload['turn_count']}"
        )
        print(
            f"  Breakdown: input={format_tokens(payload['input_tokens'])} "
            f"cache_write={format_tokens(payload['cache_write_tokens'])} "
            f"cache_read={format_tokens(payload['cache_read_tokens'])} "
            f"output={format_tokens(payload['output_tokens'])}"
        )
        if payload["by_model"]:
            print("  By model:")
            for m in payload["by_model"]:
                print(
                    f"    - {m['model']} ({m['runtime']}): {format_tokens(m['total_tokens'])} tok "
                    f"[in={format_tokens(m['input_tokens'])}, cw={format_tokens(m['cache_write_tokens'])}, "
                    f"cr={format_tokens(m['cache_read_tokens'])}, out={format_tokens(m['output_tokens'])}] "
                    f"~{format_usd(m['estimated_cost_usd'])}"
                )
        if payload["by_role"]:
            print("  By role / round:")
            for r in payload["by_role"]:
                rnd_lbl = f"R{r['round']}" if r["round"] > 0 else "R0"
                print(
                    f"    - {r['role']} ({rnd_lbl}, {r['runtime']}/{r['model']}): "
                    f"{format_tokens(r['total_tokens'])} tok ~{format_usd(r['estimated_cost_usd'])}"
                )
        return 0

    # Cross-project or single-project summary
    engine = create_db_engine()
    init_db(engine)
    with session_scope(engine) as session:
        ingest_all(session)
        if do_sync or do_rebuild:
            stmt = select(Job, Project).join(Project, Job.project_id == Project.id)
            if args.project:
                stmt = stmt.where(Project.slug == args.project)
            pairs = session.execute(stmt).all()
            synced_projects: set[int] = set()
            for j, p in pairs:
                collect_for_job(Path(p.root_path), j.job_key, replace=do_rebuild)
                synced_projects.add(p.id)
            if synced_projects:
                for proj in session.execute(select(Project).where(Project.id.in_(synced_projects))).scalars().all():
                    ingest_project(session, proj)

        agg = aggregate_usage_stats(session, project=args.project)

    if as_json:
        print(json.dumps(agg, indent=2))
        return 0

    scope_label = args.project or "all projects"
    print(f"LLM Usage Summary ({scope_label}) — {agg['tracked_jobs']} tracked job(s)")
    if agg["total_tokens"] == 0:
        print("  No token usage recorded yet. Run `factory-kit usage --sync` to scan local Claude/Codex/Pi transcripts.")
        return 0
    print(
        f"  Total: {format_tokens(agg['total_tokens'])} tokens | "
        f"Est. API-equiv: {format_usd(agg['estimated_cost_usd'])} | "
        f"Cache hit: {agg['cache_hit_rate']}%"
    )
    if agg["avg_cost_per_tracked_job"] is not None:
        print(
            f"  Avg per tracked job: {format_tokens(agg['avg_tokens_per_tracked_job'] or 0)} tok "
            f"~{format_usd(agg['avg_cost_per_tracked_job'])}"
        )
    if agg["by_model"]:
        print("  By model:")
        for m in agg["by_model"]:
            print(
                f"    - {m['model']} ({m['runtime']}): {format_tokens(m['total_tokens'])} tok "
                f"[in={format_tokens(m['input_tokens'])}, cr={format_tokens(m['cache_read_tokens'])}, "
                f"out={format_tokens(m['output_tokens'])}] ~{format_usd(m['estimated_cost_usd'])}"
            )
    return 0
