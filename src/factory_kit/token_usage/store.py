"""Per-job `usage.json` persistence and multi-runtime transcript collection."""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from factory_kit.config import get_pricing_overrides, utc_now_iso
from factory_kit.token_usage.agy import collect_agy_turns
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
from factory_kit.token_usage.pricing import estimate_cost_usd

# Schema v2 uses strict session/subagent ownership attribution (no raw tool_result grep).
# Legacy v1 files are automatically rebuilt cleanly during `collect_for_job`.
USAGE_SCHEMA_VERSION = 2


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


def _usage_slice_identity(rec: UsageRecord) -> tuple[str, str, str, str] | None:
    """Unique identity of one runtime/session/subagent/model execution inside a job."""
    if not rec.session_id:
        return None
    return (rec.runtime, rec.session_id, rec.agent_id, rec.model)


def _is_fuller_snapshot(new: UsageRecord, prev: UsageRecord) -> bool:
    return (
        new.total_tokens > prev.total_tokens
        or new.turn_count > prev.turn_count
        or (
            new.total_tokens == prev.total_tokens
            and new.estimated_cost_usd != prev.estimated_cost_usd
        )
    )


def _with_metadata_from(counts_src: UsageRecord, meta_src: UsageRecord) -> UsageRecord:
    return UsageRecord(
        record_key=meta_src.record_key,
        runtime=counts_src.runtime,
        model=counts_src.model,
        provider=counts_src.provider or meta_src.provider,
        role=meta_src.role,
        round=meta_src.round,
        session_id=counts_src.session_id,
        agent_id=counts_src.agent_id,
        input_tokens=counts_src.input_tokens,
        cache_write_tokens=counts_src.cache_write_tokens,
        cache_read_tokens=counts_src.cache_read_tokens,
        output_tokens=counts_src.output_tokens,
        reasoning_tokens=counts_src.reasoning_tokens,
        turn_count=counts_src.turn_count,
        estimated_cost_usd=counts_src.estimated_cost_usd,
        pricing_source=counts_src.pricing_source,
        reported_cost_usd=counts_src.reported_cost_usd,
        started_at=counts_src.started_at or meta_src.started_at,
        finished_at=counts_src.finished_at or meta_src.finished_at,
    )


def _pick_best_existing_key(keys: list[str], by_key: dict[str, UsageRecord]) -> str:
    def _rank(k: str) -> tuple[int, int, int, int, str]:
        r = by_key[k]
        specific_role = 1 if r.role != "subagent" else 0
        valid_round = 0 if (r.role in ("spec_writer", "orchestrator") and r.round != 0) else 1
        return (specific_role, valid_round, r.total_tokens, r.turn_count, k)

    return max(keys, key=_rank)


def upsert_job_usage_records(
    root: Path,
    job_id: str,
    new_records: list[UsageRecord],
    *,
    replace: bool = False,
    prefer_new_metadata: bool = False,
) -> dict[str, Any]:
    """Idempotently merge (or cleanly replace) records in `factory/jobs/<job-id>/usage.json`.

    Enforces that a single `(runtime, session_id, agent_id, model)` execution is never
    double-counted under multiple roles or rounds inside the same job.
    """
    path = usage_file_path(root, job_id)
    now = utc_now_iso()
    with _usage_lock(path):
        current = read_job_usage_file(root, job_id)
        current_ver = int(current.get("schema_version") or 1)
        do_replace = bool(replace) or (path.exists() and current_ver < USAGE_SCHEMA_VERSION)

        by_key: dict[str, UsageRecord] = {}
        if not do_replace:
            for raw_rec in current.get("records") or []:
                if isinstance(raw_rec, dict):
                    rec = UsageRecord.from_dict(raw_rec)
                    if rec.record_key:
                        by_key[rec.record_key] = rec

        changed = do_replace
        for rec in new_records:
            if not rec.record_key or rec.total_tokens <= 0:
                continue

            ident = _usage_slice_identity(rec)
            matching_keys = (
                [k for k, v in by_key.items() if _usage_slice_identity(v) == ident]
                if ident is not None
                else []
            )

            prev = by_key.get(rec.record_key)
            if prev is not None:
                # Self-heal any stale duplicate entries sharing the same execution identity.
                for other_key in matching_keys:
                    if other_key != rec.record_key:
                        del by_key[other_key]
                        changed = True
                if _is_fuller_snapshot(rec, prev):
                    by_key[rec.record_key] = rec
                    changed = True
                continue

            if matching_keys:
                best_key = _pick_best_existing_key(matching_keys, by_key)
                for other_key in matching_keys:
                    if other_key != best_key:
                        del by_key[other_key]
                        changed = True
                prev = by_key[best_key]
                replace_meta = (
                    prefer_new_metadata
                    or (prev.role == "subagent" and rec.role != "subagent")
                    or (
                        prev.role in ("spec_writer", "orchestrator")
                        and prev.round != 0
                        and rec.role == prev.role
                        and rec.round == 0
                    )
                )
                if replace_meta:
                    del by_key[best_key]
                    by_key[rec.record_key] = rec if _is_fuller_snapshot(rec, prev) or rec.total_tokens == prev.total_tokens else _with_metadata_from(prev, rec)
                    changed = True
                elif _is_fuller_snapshot(rec, prev):
                    by_key[best_key] = _with_metadata_from(rec, prev)
                    changed = True
                continue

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
        if (changed and (ordered or path.exists())) or (ordered and not path.exists()):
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
    _job, known_jobs = _read_board_context(root.expanduser().resolve(), job_id)

    collected_records: list[UsageRecord] = []
    if kind == "claude":
        groups = collect_claude_turns(
            worktree=cwd,
            repo_root=None,
            job_id=job_id,
            known_jobs=known_jobs,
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
            known_jobs=known_jobs,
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
            known_jobs=known_jobs,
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

    return upsert_job_usage_records(root, job_id, collected_records, prefer_new_metadata=True)


_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")


def _extract_agy_json_payload(raw_output: str) -> dict[str, Any] | None:
    """Extract the trailing JSON object emitted by `agy -p --output-format json`."""
    if not raw_output:
        return None
    cleaned = _ANSI_RE.sub("", raw_output).replace("\r\n", "\n").replace("\r", "\n")
    for line in reversed(cleaned.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                return obj
        except json.JSONDecodeError:
            continue

    # Fallback for PTY column-wrapped single-line JSON output
    decoder = json.JSONDecoder()
    idx = cleaned.rfind('{"conversation_id"')
    if idx == -1:
        idx = cleaned.rfind("{")
    if idx != -1:
        tail = cleaned[idx:]
        for candidate in (tail.replace("\n", ""), tail.replace("\n", " ")):
            try:
                obj, _end = decoder.raw_decode(candidate)
                if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                    return obj
            except json.JSONDecodeError:
                continue
    return None


def _extract_model_from_argv(argv: list[str] | None, default: str = "antigravity-auto") -> str:
    args = list(argv or [])
    for idx, token in enumerate(args):
        if token == "--model" and idx + 1 < len(args) and str(args[idx + 1]).strip():
            return str(args[idx + 1]).strip()
        if token.startswith("--model=") and token.split("=", 1)[1].strip():
            return token.split("=", 1)[1].strip()
    return default


def record_agy_dispatch_usage(
    root: Path,
    job_id: str,
    *,
    role: str,
    round_num: int,
    agy_output_text: str,
    argv: list[str] | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
) -> dict[str, Any] | None:
    """Parse JSON output from a one-shot `agy -p --output-format json` dispatch and persist usage."""
    parsed = _extract_agy_json_payload(agy_output_text)
    if not parsed:
        return None
    usage = parsed.get("usage")
    if not isinstance(usage, dict):
        return None

    input_tokens = max(0, int(usage.get("input_tokens") or 0))
    cache_read_tokens = max(0, int(usage.get("cache_read_tokens") or 0))
    output_tokens = max(0, int(usage.get("output_tokens") or 0))
    reasoning_tokens = max(0, int(usage.get("thinking_tokens") or usage.get("reasoning_tokens") or 0))
    if input_tokens + cache_read_tokens + output_tokens <= 0:
        return None

    norm_role = normalize_usage_role(role)
    model = _extract_model_from_argv(argv)
    session_id = str(parsed.get("conversation_id") or "").strip()
    turns = max(1, int(parsed.get("num_turns") or 1))
    overrides = get_pricing_overrides()
    cost_usd, pricing_source = estimate_cost_usd(
        model=model,
        input_tokens=input_tokens,
        cache_write_tokens=0,
        cache_read_tokens=cache_read_tokens,
        output_tokens=output_tokens,
        overrides=overrides,
    )
    record_key = f"agy:{session_id or f'r{round_num}-{norm_role}'}:r{int(round_num)}:{norm_role}:{model}"
    rec = UsageRecord(
        record_key=record_key,
        runtime="agy",
        model=model,
        provider="antigravity",
        role=norm_role,
        round=int(round_num),
        session_id=session_id,
        input_tokens=input_tokens,
        cache_write_tokens=0,
        cache_read_tokens=cache_read_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        turn_count=turns,
        estimated_cost_usd=cost_usd,
        pricing_source=pricing_source,
        started_at=started_at,
        finished_at=finished_at,
    )
    return upsert_job_usage_records(root, job_id, [rec], replace=False, prefer_new_metadata=True)


def _read_board_context(root: Path, job_id: str) -> tuple[dict[str, Any] | None, frozenset[str]]:
    board_path = root / "factory" / "board.json"
    if not board_path.exists():
        return None, frozenset()
    try:
        data = json.loads(board_path.read_text(encoding="utf-8"))
        jobs = [j for j in (data.get("jobs") or []) if isinstance(j, dict) and j.get("id")]
        known = frozenset(str(j["id"]) for j in jobs)
        for j in jobs:
            if j.get("id") == job_id:
                return j, known
        return None, known
    except (OSError, json.JSONDecodeError):
        return None, frozenset()


def collect_for_job(
    root: Path,
    job_id: str,
    *,
    replace: bool = False,
    claude_projects_dir: Path | None = None,
    codex_sessions_dir: Path | None = None,
    pi_sessions_dir: Path | None = None,
    agy_brain_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Scan Claude Code, Codex, Pi, and Antigravity transcripts for a job and persist `usage.json`."""
    resolved_root = root.expanduser().resolve()
    job_obj, known_jobs = _read_board_context(resolved_root, job_id)
    job = job_obj or {}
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
    # Track (runtime, session_id, agent_id) already attributed by explicit dispatch windows so the
    # general scan never double-counts the same session under a different inferred role/round.
    claimed_slices: set[tuple[str, str, str]] = set()

    # 1. Exact dispatch windows recorded on job.runtime.dispatches
    runtime_obj = job.get("runtime") if isinstance(job.get("runtime"), dict) else {}
    for disp in runtime_obj.get("dispatches") or []:
        if not isinstance(disp, dict) or disp.get("machine"):
            continue
        d_kind = str(disp.get("kind") or "").lower()
        d_role = normalize_usage_role(disp.get("role"))
        d_round = 0 if d_role in ("spec_writer", "orchestrator") else int(disp.get("round") or 0)
        d_cwd = resolved_root if d_role == "spec_writer" else wt_path
        d_since, d_until = _pad_window(disp.get("started_at"), disp.get("finished_at"))
        if d_kind == "claude":
            d_groups = collect_claude_turns(
                worktree=d_cwd if d_cwd != resolved_root else None,
                repo_root=resolved_root if d_cwd == resolved_root else None,
                job_id=job_id,
                known_jobs=known_jobs,
                since_ts=d_since,
                until_ts=d_until,
                role_override=d_role,
                claude_projects_dir=claude_projects_dir,
            )
        elif d_kind == "codex":
            d_groups = collect_codex_turns(
                worktree=d_cwd if d_cwd != resolved_root else None,
                repo_root=resolved_root if d_cwd == resolved_root else None,
                job_id=job_id,
                known_jobs=known_jobs,
                since_ts=d_since,
                until_ts=d_until,
                role_override=d_role,
                codex_sessions_dir=codex_sessions_dir,
            )
        elif d_kind == "pi":
            d_groups = collect_pi_turns(
                worktree=d_cwd if d_cwd != resolved_root else None,
                repo_root=resolved_root if d_cwd == resolved_root else None,
                job_id=job_id,
                known_jobs=known_jobs,
                since_ts=d_since,
                until_ts=d_until,
                role_override=d_role,
                pi_sessions_dir=pi_sessions_dir,
            )
        else:
            d_groups = []
        for turns, eff_role, _rnd in d_groups:
            agg = aggregate_turns_to_records(
                turns,
                role=eff_role or d_role,
                round_num=d_round,
                pricing_overrides=overrides,
            )
            for rec in agg:
                claimed_slices.add((rec.runtime, rec.session_id, rec.agent_id))
            records.extend(agg)

    # 2. General scan across Claude, Codex, Pi, and Antigravity for worktree + strictly-owned repo-root sessions
    for collector_fn, kw_dir_name, custom_dir in (
        (collect_claude_turns, "claude_projects_dir", claude_projects_dir),
        (collect_codex_turns, "codex_sessions_dir", codex_sessions_dir),
        (collect_pi_turns, "pi_sessions_dir", pi_sessions_dir),
        (collect_agy_turns, "agy_brain_dirs", agy_brain_dirs),
    ):
        kwargs: dict[str, Any] = {
            "worktree": wt_path,
            "repo_root": resolved_root,
            "job_id": job_id,
            "known_jobs": known_jobs,
            "since_ts": since_ts,
            "until_ts": until_ts,
            kw_dir_name: custom_dir,
        }
        for turns, eff_role, inferred_rnd in collector_fn(**kwargs):
            unclaimed = [
                t for t in turns if (t.runtime, t.session_id, t.agent_id) not in claimed_slices
            ]
            if not unclaimed:
                continue
            if eff_role in ("spec_writer", "orchestrator"):
                rnd = 0
            else:
                rnd = inferred_rnd if inferred_rnd > 0 else default_round
            records.extend(
                aggregate_turns_to_records(
                    unclaimed,
                    role=eff_role,
                    round_num=rnd,
                    pricing_overrides=overrides,
                )
            )

    return upsert_job_usage_records(resolved_root, job_id, records, replace=replace)
