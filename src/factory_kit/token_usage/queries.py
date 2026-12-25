"""Database aggregation helpers for per-job and cross-project LLM token usage."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from factory_kit.db.models import Job, JobTokenUsage, Project
from factory_kit.token_usage.models import UsageRecord, summarize_records


def _row_to_record(row: JobTokenUsage) -> UsageRecord:
    return UsageRecord(
        record_key=row.record_key,
        runtime=row.runtime,
        model=row.model,
        provider=row.provider,
        role=row.role,
        round=row.round,
        session_id=row.session_id,
        agent_id=row.agent_id,
        input_tokens=row.input_tokens,
        cache_write_tokens=row.cache_write_tokens,
        cache_read_tokens=row.cache_read_tokens,
        output_tokens=row.output_tokens,
        reasoning_tokens=row.reasoning_tokens,
        turn_count=row.turn_count,
        estimated_cost_usd=row.estimated_cost_usd,
        pricing_source=row.pricing_source,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


def summarize_job_usage_compact(rows: list[JobTokenUsage]) -> dict[str, Any] | None:
    """Compact summary attached to `JobSummary` list items and board cards."""
    if not rows:
        return None
    total_tokens = 0
    input_tokens = 0
    cache_write_tokens = 0
    cache_read_tokens = 0
    output_tokens = 0
    total_cost = 0.0
    models: set[str] = set()
    runtimes: set[str] = set()
    for r in rows:
        total_tokens += int(r.total_tokens or 0)
        input_tokens += int(r.input_tokens or 0)
        cache_write_tokens += int(r.cache_write_tokens or 0)
        cache_read_tokens += int(r.cache_read_tokens or 0)
        output_tokens += int(r.output_tokens or 0)
        total_cost += float(r.estimated_cost_usd or 0.0)
        if r.model:
            models.add(r.model)
        if r.runtime:
            runtimes.add(r.runtime)
    return {
        "total_tokens": total_tokens,
        "input_tokens": input_tokens,
        "cache_write_tokens": cache_write_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
        "estimated_cost_usd": round(total_cost, 6),
        "models": sorted(models),
        "runtimes": sorted(runtimes),
    }


def summarize_job_usage_detail(rows: list[JobTokenUsage]) -> dict[str, Any]:
    """Full breakdown attached to `JobDetail` and `/api/jobs/{project}/{job}/usage`."""
    records = [_row_to_record(r) for r in rows]
    summary = summarize_records(records)
    return {
        **summary,
        "records": [rec.to_dict() for rec in records],
    }


def aggregate_usage_stats(
    session: Session,
    *,
    project: str | None = None,
    exclude: list[str] | None = None,
) -> dict[str, Any]:
    """Cross-project and per-model/per-project LLM usage aggregation for `/api/stats`."""
    stmt = (
        select(JobTokenUsage, Job.id, Project.slug)
        .join(Job, JobTokenUsage.job_id == Job.id)
        .join(Project, Job.project_id == Project.id)
    )
    if project and project != "all":
        stmt = stmt.where(Project.slug == project)
    if exclude:
        stmt = stmt.where(Project.slug.notin_(exclude))

    rows = session.execute(stmt).all()
    if not rows:
        return {
            "tracked_jobs": 0,
            "input_tokens": 0,
            "cache_write_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
            "cache_hit_rate": 0.0,
            "turn_count": 0,
            "estimated_cost_usd": 0.0,
            "avg_cost_per_tracked_job": None,
            "avg_tokens_per_tracked_job": None,
            "unpriced_models": [],
            "by_model": [],
            "by_runtime": [],
            "by_project": {},
        }

    records: list[UsageRecord] = []
    tracked_job_ids: set[int] = set()
    by_proj_map: dict[str, dict[str, Any]] = {}

    for urow, job_id, proj_slug in rows:
        rec = _row_to_record(urow)
        records.append(rec)
        tracked_job_ids.add(int(job_id))
        pb = by_proj_map.setdefault(
            proj_slug,
            {
                "tracked_job_ids": set(),
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
            },
        )
        pb["tracked_job_ids"].add(int(job_id))
        pb["total_tokens"] += rec.total_tokens
        pb["estimated_cost_usd"] += rec.estimated_cost_usd

    summary = summarize_records(records)
    tracked_count = len(tracked_job_ids)
    total_cost = float(summary["estimated_cost_usd"])
    total_tokens = int(summary["total_tokens"])

    by_project = {
        slug: {
            "tracked_jobs": len(pb["tracked_job_ids"]),
            "total_tokens": int(pb["total_tokens"]),
            "estimated_cost_usd": round(float(pb["estimated_cost_usd"]), 6),
        }
        for slug, pb in by_proj_map.items()
    }

    return {
        "tracked_jobs": tracked_count,
        "input_tokens": summary["input_tokens"],
        "cache_write_tokens": summary["cache_write_tokens"],
        "cache_read_tokens": summary["cache_read_tokens"],
        "output_tokens": summary["output_tokens"],
        "reasoning_tokens": summary["reasoning_tokens"],
        "total_tokens": total_tokens,
        "cache_hit_rate": summary["cache_hit_rate"],
        "turn_count": summary["turn_count"],
        "estimated_cost_usd": total_cost,
        "avg_cost_per_tracked_job": round(total_cost / tracked_count, 6) if tracked_count else None,
        "avg_tokens_per_tracked_job": int(total_tokens / tracked_count) if tracked_count else None,
        "unpriced_models": summary["unpriced_models"],
        "by_model": summary["by_model"],
        "by_runtime": summary["by_runtime"],
        "by_project": by_project,
    }
