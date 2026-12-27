"""Fast, non-blocking hook handler for Claude Code Stop / SubagentStop token capture."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from factory_kit.config import get_pricing_overrides
from factory_kit.token_usage.agy import (
    infer_agy_transcript_meta,
    parse_agy_main_session_for_job,
    parse_agy_transcript,
    resolve_agy_main_session_owner_jobs,
)
from factory_kit.token_usage.claude import (
    infer_claude_transcript_meta,
    parse_claude_main_session_for_job,
    parse_claude_transcript,
    resolve_main_session_owner_jobs,
)
from factory_kit.token_usage.models import aggregate_turns_to_records, normalize_usage_role
from factory_kit.token_usage.store import _pad_window, upsert_job_usage_records

_JOB_ID_IN_PATH_RE = re.compile(r"(?:\.worktrees|factory/jobs)/([A-Za-z0-9][A-Za-z0-9._-]*)")


def _find_factory_root(cwd: Path) -> Path | None:
    cur = cwd.expanduser().resolve()
    # If inside <repo>/.worktrees/<job-id>/..., jump to <repo>
    parts = cur.parts
    if ".worktrees" in parts:
        idx = parts.index(".worktrees")
        if idx > 0:
            candidate = Path(*parts[:idx])
            if (candidate / "factory" / "board.json").exists():
                return candidate
    for parent in (cur, *cur.parents):
        if (parent / "factory" / "board.json").exists():
            return parent
        if (parent / ".git").exists():
            break
    return None


def _load_board_jobs(root: Path) -> list[dict[str, Any]]:
    board_path = root / "factory" / "board.json"
    if not board_path.exists():
        return []
    try:
        board = json.loads(board_path.read_text(encoding="utf-8"))
        return [j for j in (board.get("jobs") or []) if isinstance(j, dict) and j.get("id")]
    except (OSError, json.JSONDecodeError):
        return []


def _resolve_job_for_hook(
    root: Path,
    cwd: Path,
    *,
    transcript_path: Path,
    is_subagent: bool,
    jobs: list[dict[str, Any]],
) -> tuple[str | None, int, bool]:
    """Infer `(job_id, round_num, is_multi_job_main)` strictly without grepping tool outputs."""
    by_id = {str(j["id"]): j for j in jobs}
    known_jobs = frozenset(by_id.keys())

    # 1. Exact match from cwd inside .worktrees/<job-id>
    cwd_norm = str(cwd.expanduser().resolve()).replace("\\", "/")
    m_cwd = _JOB_ID_IN_PATH_RE.search(cwd_norm)
    if m_cwd and m_cwd.group(1) in by_id:
        j = by_id[m_cwd.group(1)]
        return str(j["id"]), int(j.get("round") or 0), False

    if is_subagent:
        meta = infer_claude_transcript_meta(transcript_path, known_jobs=known_jobs)
        owner = str(meta.get("owner_job_id") or "")
        if owner and owner in by_id:
            j = by_id[owner]
            return owner, int(j.get("round") or 0), False
        # Subagent without explicit job in first prompt: inherit sole parent session owner if available
        if transcript_path.parent.name == "subagents":
            parent_main = transcript_path.parent.parent.with_suffix(".jsonl")
            if parent_main.exists():
                owners, _last = resolve_main_session_owner_jobs(parent_main, known_jobs=known_jobs)
                if len(owners) == 1:
                    sole = next(iter(owners))
                    if sole in by_id:
                        j = by_id[sole]
                        return sole, int(j.get("round") or 0), False
    else:
        owners, last_active = resolve_main_session_owner_jobs(transcript_path, known_jobs=known_jobs)
        if len(owners) == 1:
            sole = next(iter(owners))
            if sole in by_id:
                j = by_id[sole]
                return sole, int(j.get("round") or 0), False
        if len(owners) > 1 and last_active in by_id:
            j = by_id[last_active]
            return last_active, int(j.get("round") or 0), True

    # Fallback: single active non-terminal job in the repo ONLY when transcript has no job signal at all
    active = [j for j in jobs if str(j.get("stage") or "") not in ("merged", "failed")]
    if len(active) == 1:
        j = active[0]
        return str(j["id"]), int(j.get("round") or 0), False

    return None, 0, False


def _process_agy_usage_hook_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Process one Antigravity (App/CLI/IDE) Stop hook JSON payload."""
    candidate_dirs: list[Path] = []
    cwd_str = str(payload.get("cwd") or "").strip()
    if cwd_str:
        candidate_dirs.append(Path(cwd_str))
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for wp in ws_paths:
            if isinstance(wp, str) and wp.strip():
                candidate_dirs.append(Path(wp.strip()))

    root: Path | None = None
    eff_cwd: Path | None = None
    for cand in candidate_dirs:
        found = _find_factory_root(cand)
        if found is not None:
            root = found
            eff_cwd = cand
            break
    if root is None or eff_cwd is None:
        return {"recorded": False, "reason": "not_factory_repo"}

    tpath_str = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").strip()
    transcript_path = Path(tpath_str).expanduser() if tpath_str else None
    if transcript_path is None or not transcript_path.exists():
        return {"recorded": False, "reason": "missing_transcript"}

    jobs = _load_board_jobs(root)
    if not jobs:
        return {"recorded": False, "reason": "no_jobs"}
    by_id = {str(j["id"]): j for j in jobs}
    known_jobs = frozenset(by_id.keys())
    meta = infer_agy_transcript_meta(transcript_path, known_jobs=known_jobs)
    is_subagent = bool(meta.get("is_subagent"))

    job_id: str | None = None
    cwd_norm = str(eff_cwd.expanduser().resolve()).replace("\\", "/")
    m_cwd = _JOB_ID_IN_PATH_RE.search(cwd_norm)
    if m_cwd and m_cwd.group(1) in by_id:
        job_id = m_cwd.group(1)
    elif is_subagent:
        owner = str(meta.get("owner_job_id") or "")
        if owner in by_id:
            job_id = owner
    else:
        owners, last_active = resolve_agy_main_session_owner_jobs(transcript_path, known_jobs=known_jobs)
        if len(owners) == 1:
            sole = next(iter(owners))
            if sole in by_id:
                job_id = sole
        elif len(owners) > 1 and last_active in by_id:
            job_id = last_active

    if not job_id:
        return {"recorded": False, "reason": "no_matching_job"}

    job_obj = by_id[job_id]
    board_round = int(job_obj.get("round") or 0)

    if is_subagent:
        eff_role = normalize_usage_role(meta.get("inferred_role"), default="subagent")
        if eff_role in ("spec_writer", "orchestrator"):
            eff_round = 0
        else:
            inferred_round = int(meta.get("inferred_round") or 0)
            eff_round = inferred_round if inferred_round > 0 else board_round
        turns = parse_agy_transcript(
            transcript_path,
            session_id_override=meta.get("parent_session_id") or meta["conv_id"],
            agent_id_override=meta["conv_id"],
            role_override=eff_role,
        )
    else:
        eff_role = "orchestrator"
        eff_round = 0
        since_ts, until_ts = _pad_window(job_obj.get("started_at"), None, pad_before_s=120, pad_after_s=300)
        turns = parse_agy_main_session_for_job(
            transcript_path,
            target_job_id=job_id,
            known_jobs=known_jobs,
            since_ts=since_ts,
            until_ts=until_ts,
            role_override=eff_role,
        )

    if not turns:
        return {"recorded": False, "reason": "no_usage_turns", "job_id": job_id}

    records = aggregate_turns_to_records(
        turns,
        role=eff_role,
        round_num=eff_round,
        pricing_overrides=get_pricing_overrides(),
    )
    res = upsert_job_usage_records(
        root,
        job_id,
        records,
        prefer_new_metadata=bool(meta.get("agent_type")),
    )
    try:
        from factory_kit.workflow import sync_repo_to_db

        sync_repo_to_db(root)
    except Exception:
        pass
    return {
        "recorded": True,
        "runtime": "agy",
        "job_id": job_id,
        "role": eff_role,
        "round": eff_round,
        "records": len(records),
        "total_tokens": res["summary"]["total_tokens"],
        "estimated_cost_usd": res["summary"]["estimated_cost_usd"],
    }


def process_usage_hook_payload(payload: dict[str, Any], runtime: str = "claude") -> dict[str, Any]:
    """Process one Claude Code or Antigravity Stop/SubagentStop hook JSON payload."""
    rt = str(runtime or "claude").strip().lower()
    if rt in ("antigravity", "agy"):
        return _process_agy_usage_hook_payload(payload)
    if rt != "claude":
        return {"recorded": False, "reason": f"unsupported_runtime:{runtime}"}

    cwd_str = str(payload.get("cwd") or "").strip()
    if not cwd_str:
        return {"recorded": False, "reason": "missing_cwd"}
    cwd = Path(cwd_str)
    root = _find_factory_root(cwd)
    if root is None:
        return {"recorded": False, "reason": "not_factory_repo"}

    agent_transcript = str(payload.get("agent_transcript_path") or "").strip()
    main_transcript = str(payload.get("transcript_path") or "").strip()
    transcript_path = (
        Path(agent_transcript or main_transcript).expanduser()
        if (agent_transcript or main_transcript)
        else None
    )
    if transcript_path is None or not transcript_path.exists():
        return {"recorded": False, "reason": "missing_transcript"}

    jobs = _load_board_jobs(root)
    known_jobs = frozenset(str(j["id"]) for j in jobs)
    meta = infer_claude_transcript_meta(transcript_path, known_jobs=known_jobs)

    agent_type = str(payload.get("agent_type") or "").strip()
    is_subagent = bool(agent_transcript or agent_type or meta.get("agent_id"))

    job_id, board_round, is_multi_job_main = _resolve_job_for_hook(
        root,
        cwd,
        transcript_path=transcript_path,
        is_subagent=is_subagent,
        jobs=jobs,
    )
    if not job_id:
        return {"recorded": False, "reason": "no_matching_job"}

    if agent_type:
        eff_role = normalize_usage_role(agent_type)
    elif is_subagent:
        eff_role = normalize_usage_role(meta.get("inferred_role"), default="subagent")
    else:
        eff_role = "orchestrator"

    if eff_role in ("spec_writer", "orchestrator"):
        eff_round = 0
    else:
        inferred_round = int(meta.get("inferred_round") or 0)
        eff_round = inferred_round if inferred_round > 0 else board_round

    if is_multi_job_main and not is_subagent:
        turns = parse_claude_main_session_for_job(
            transcript_path,
            target_job_id=job_id,
            known_jobs=known_jobs,
            role_override=eff_role,
        )
    else:
        turns = parse_claude_transcript(transcript_path, role_override=eff_role)

    if not turns:
        return {"recorded": False, "reason": "no_usage_turns", "job_id": job_id}

    records = aggregate_turns_to_records(
        turns,
        role=eff_role,
        round_num=eff_round,
        pricing_overrides=get_pricing_overrides(),
    )
    res = upsert_job_usage_records(
        root,
        job_id,
        records,
        prefer_new_metadata=bool(agent_type or meta.get("agent_type")),
    )
    try:
        from factory_kit.workflow import sync_repo_to_db

        sync_repo_to_db(root)
    except Exception:
        pass
    return {
        "recorded": True,
        "job_id": job_id,
        "role": eff_role,
        "round": eff_round,
        "records": len(records),
        "total_tokens": res["summary"]["total_tokens"],
        "estimated_cost_usd": res["summary"]["estimated_cost_usd"],
    }


def run_usage_hook_stdin(runtime: str = "claude") -> int:
    """Entry point for `factory-kit usage-hook`. Never blocks the agent (always exits 0)."""
    rt = str(runtime or "claude").strip().lower()
    try:
        raw = sys.stdin.read().strip()
        if raw:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                process_usage_hook_payload(payload, runtime=rt)
    except Exception:
        # Telemetry hooks must never interrupt the coding agent
        pass
    if rt in ("antigravity", "agy"):
        # Antigravity Stop hooks expect valid protojson on stdout; empty object allows stopping cleanly.
        print("{}")
    return 0
