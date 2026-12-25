"""Per-job `usage.json` persistence and multi-runtime transcript collection."""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from factory_kit.config import get_pricing_overrides, utc_now_iso
from factory_kit.token_usage.claude import collect_claude_turns
from factory_kit.token_usage.codex import collect_codex_turns
from factory_kit.token_usage.models import (
    UsageRecord,
    aggregate_turns_to_records,
    normalize_usage_role,
    parse_iso_utc,
    summarize_records,
)
from factory_kit.token_usage.pi import collect_pi_turns

USAGE_SCHEMA_VERSION = 1


def usage_file_path(root: Path, job_id: str) -> Path:
    return root.expanduser().resolve() / "factory" / "jobs" / job_id / "usage.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def _usage_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(".usage.lock")
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def read_job_usage_file(root: Path, job_id: str) -> dict[str, Any]:
    path = usage_file_path(root, job_id)
    if not path.exists():
        return {
            "schema_version": USAGE_SCHEMA_VERSION,
            "job_id": job_id,
            "updated_at": None,
            "records": [],
            "summary": summarize_records([]),
        }
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("records"), list):
            return raw
    except (OSError, json.JSONDecodeError):
        pass
    return {
        "schema_version": USAGE_SCHEMA_VERSION,
        "job_id": job_id,
        "updated_at": None,
        "records": [],
        "summary": summarize_records([]),
    }


def upsert_job_usage_records(
    root: Path,
    job_id: str,
    new_records: list[UsageRecord],
) -> dict[str, Any]:
    """Idempotently merge `new_records` into `factory/jobs/<job-id>/usage.json`."""
    path = usage_file_path(root, job_id)
    now = utc_now_iso()
    with _usage_lock(path):
        current = read_job_usage_file(root, job_id)
        by_key: dict[str, UsageRecord] = {}
        for raw_rec in current.get("records") or []:
            if isinstance(raw_rec, dict):
                rec = UsageRecord.from_dict(raw_rec)
                if rec.record_key:
                    by_key[rec.record_key] = rec

        changed = False
        for rec in new_records:
            if not rec.record_key or rec.total_tokens <= 0:
                continue
            prev = by_key.get(rec.record_key)
            if prev is None:
                by_key[rec.record_key] = rec
                changed = True
                continue
            # Keep the fuller/newer snapshot for the same (runtime, session, agent, role, round, model)
            if (
                rec.total_tokens > prev.total_tokens
                or rec.turn_count > prev.turn_count
                or (
                    rec.total_tokens == prev.total_tokens
                    and rec.estimated_cost_usd != prev.estimated_cost_usd
                )
            ):
                by_key[rec.record_key] = rec
                changed = True

        ordered = [by_key[k] for k in sorted(by_key.keys())]
        summary = summarize_records(ordered)
        payload = {
            "schema_version": USAGE_SCHEMA_VERSION,
            "job_id": job_id,
            "updated_at": now if changed or not current.get("updated_at") else current.get("updated_at"),
            "records": [r.to_dict() for r in ordered],
            "summary": summary,
        }
        if changed or (ordered and not path.exists()):
            _atomic_write_json(path, payload)
        return payload


def _pad_window(
    started_at: str | None,
    finished_at: str | None,
    *,
    pad_before_s: int = 30,
    pad_after_s: int = 120,
) -> tuple[str | None, str | None]:
    s_dt = parse_iso_utc(started_at)
    f_dt = parse_iso_utc(finished_at)
    since = (s_dt - dt.timedelta(seconds=pad_before_s)).strftime("%Y-%m-%dT%H:%M:%SZ") if s_dt else None
    until = (f_dt + dt.timedelta(seconds=pad_after_s)).strftime("%Y-%m-%dT%H:%M:%SZ") if f_dt else None
    return since, until


def collect_for_dispatch(
    root: Path,
    job_id: str,
    *,
    runtime_kind: str,
    role: str,
    round_num: int,
    cwd: Path,
    started_at: str | None,
    finished_at: str | None,
    claude_projects_dir: Path | None = None,
    codex_sessions_dir: Path | None = None,
    pi_sessions_dir: Path | None = None,
) -> dict[str, Any]:
    """Collect token usage for one completed local Herdr worker dispatch."""
    kind = str(runtime_kind or "").strip().lower()
    norm_role = normalize_usage_role(role)
    since_ts, until_ts = _pad_window(started_at, finished_at)
    overrides = get_pricing_overrides()

    collected_records: list[UsageRecord] = []
    if kind == "claude":
        groups = collect_claude_turns(
            worktree=cwd,
            repo_root=None,
            job_id=job_id,
            since_ts=since_ts,
            until_ts=until_ts,
            role_override=norm_role,
            claude_projects_dir=claude_projects_dir,
        )
    elif kind == "codex":
        groups = collect_codex_turns(
            worktree=cwd,
            repo_root=None,
            job_id=job_id,
            since_ts=since_ts,
            until_ts=until_ts,
            role_override=norm_role,
            codex_sessions_dir=codex_sessions_dir,
        )
    elif kind == "pi":
        groups = collect_pi_turns(
            worktree=cwd,
            repo_root=None,
            job_id=job_id,
            since_ts=since_ts,
            until_ts=until_ts,
            role_override=norm_role,
            pi_sessions_dir=pi_sessions_dir,
        )
    else:
        groups = []

    for turns, eff_role, _inferred_rnd in groups:
        collected_records.extend(
            aggregate_turns_to_records(
                turns,
                role=eff_role or norm_role,
                round_num=round_num,
                pricing_overrides=overrides,
            )
        )

    return upsert_job_usage_records(root, job_id, collected_records)


def _read_board_job(root: Path, job_id: str) -> dict[str, Any] | None:
    board_path = root / "factory" / "board.json"
    if not board_path.exists():
        return None
    try:
        data = json.loads(board_path.read_text(encoding="utf-8"))
        for j in data.get("jobs") or []:
            if isinstance(j, dict) and j.get("id") == job_id:
                return j
    except (OSError, json.JSONDecodeError):
        pass
    return None


def collect_for_job(
    root: Path,
    job_id: str,
    *,
    claude_projects_dir: Path | None = None,
    codex_sessions_dir: Path | None = None,
    pi_sessions_dir: Path | None = None,
) -> dict[str, Any]:
    """Scan Claude Code, Codex, and Pi transcripts for a job and merge into `usage.json`."""
    resolved_root = root.expanduser().resolve()
    job = _read_board_job(resolved_root, job_id) or {}
    wt_rel = str(job.get("worktree") or f".worktrees/{job_id}")
    wt_path = Path(wt_rel) if Path(wt_rel).is_absolute() else (resolved_root / wt_rel)

    started_at = job.get("started_at")
    stage = str(job.get("stage") or "")
    # For terminal jobs, bound until_ts near updated; for active jobs leave upper bound open.
    finished_at = job.get("updated") if stage in ("merged", "failed") else None
    since_ts, until_ts = _pad_window(started_at, finished_at, pad_before_s=60, pad_after_s=300)
    overrides = get_pricing_overrides()
    default_round = int(job.get("round") or 0)

    records: list[UsageRecord] = []

    # 1. Exact dispatch windows recorded on job.runtime.dispatches
    runtime_obj = job.get("runtime") if isinstance(job.get("runtime"), dict) else {}
    for disp in runtime_obj.get("dispatches") or []:
        if not isinstance(disp, dict) or disp.get("machine"):
            continue
        d_kind = str(disp.get("kind") or "").lower()
        d_role = normalize_usage_role(disp.get("role"))
        d_round = int(disp.get("round") or 0)
        d_cwd = resolved_root if d_role == "spec_writer" else wt_path
        d_since, d_until = _pad_window(disp.get("started_at"), disp.get("finished_at"))
        if d_kind == "claude":
            d_groups = collect_claude_turns(
                worktree=d_cwd,
                job_id=job_id,
                since_ts=d_since,
                until_ts=d_until,
                role_override=d_role,
                claude_projects_dir=claude_projects_dir,
            )
        elif d_kind == "codex":
            d_groups = collect_codex_turns(
                worktree=d_cwd,
                job_id=job_id,
                since_ts=d_since,
                until_ts=d_until,
                role_override=d_role,
                codex_sessions_dir=codex_sessions_dir,
            )
        elif d_kind == "pi":
            d_groups = collect_pi_turns(
                worktree=d_cwd,
                job_id=job_id,
                since_ts=d_since,
                until_ts=d_until,
                role_override=d_role,
                pi_sessions_dir=pi_sessions_dir,
            )
        else:
            d_groups = []
        for turns, eff_role, _rnd in d_groups:
            records.extend(
                aggregate_turns_to_records(
                    turns,
                    role=eff_role or d_role,
                    round_num=d_round,
                    pricing_overrides=overrides,
                )
            )

    # 2. General scan across Claude, Codex, and Pi for worktree + job-mentioning repo-root sessions
    for collector_fn, kw_dir_name, custom_dir in (
        (collect_claude_turns, "claude_projects_dir", claude_projects_dir),
        (collect_codex_turns, "codex_sessions_dir", codex_sessions_dir),
        (collect_pi_turns, "pi_sessions_dir", pi_sessions_dir),
    ):
        kwargs: dict[str, Any] = {
            "worktree": wt_path,
            "repo_root": resolved_root,
            "job_id": job_id,
            "since_ts": since_ts,
            "until_ts": until_ts,
            kw_dir_name: custom_dir,
        }
        for turns, eff_role, inferred_rnd in collector_fn(**kwargs):
            rnd = inferred_rnd if inferred_rnd > 0 else (0 if eff_role in ("spec_writer", "orchestrator") else default_round)
            records.extend(
                aggregate_turns_to_records(
                    turns,
                    role=eff_role,
                    round_num=rnd,
                    pricing_overrides=overrides,
                )
            )

    return upsert_job_usage_records(resolved_root, job_id, records)
