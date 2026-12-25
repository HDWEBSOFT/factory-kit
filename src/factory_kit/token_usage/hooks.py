"""Fast, non-blocking hook handler for Claude Code Stop / SubagentStop token capture."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from factory_kit.config import get_pricing_overrides
from factory_kit.token_usage.claude import infer_claude_transcript_meta, parse_claude_transcript
from factory_kit.token_usage.models import aggregate_turns_to_records, normalize_usage_role
from factory_kit.token_usage.store import upsert_job_usage_records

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


def _resolve_job_for_hook(
    root: Path,
    cwd: Path,
    text_sample: str,
) -> tuple[str | None, int]:
    """Infer `(job_id, round_num)` from worktree path, transcript text, or single active job."""
    board_path = root / "factory" / "board.json"
    if not board_path.exists():
        return None, 0
    try:
        board = json.loads(board_path.read_text(encoding="utf-8"))
        jobs = [j for j in (board.get("jobs") or []) if isinstance(j, dict) and j.get("id")]
    except (OSError, json.JSONDecodeError):
        return None, 0

    by_id = {str(j["id"]): j for j in jobs}

    # 1. Exact match from cwd inside .worktrees/<job-id>
    cwd_norm = str(cwd.expanduser().resolve()).replace("\\", "/")
    m_cwd = _JOB_ID_IN_PATH_RE.search(cwd_norm)
    if m_cwd and m_cwd.group(1) in by_id:
        j = by_id[m_cwd.group(1)]
        return str(j["id"]), int(j.get("round") or 0)

    # 2. Explicit reference in subagent/session prompt text (factory/jobs/<job-id> or .worktrees/<job-id>)
    if text_sample:
        for m in _JOB_ID_IN_PATH_RE.finditer(text_sample):
            cand = m.group(1)
            if cand in by_id:
                j = by_id[cand]
                return str(j["id"]), int(j.get("round") or 0)
        for jid, j in by_id.items():
            if jid in text_sample:
                return jid, int(j.get("round") or 0)

    # 3. Single active non-terminal job in the repo
    active = [j for j in jobs if str(j.get("stage") or "") not in ("merged", "failed")]
    if len(active) == 1:
        j = active[0]
        return str(j["id"]), int(j.get("round") or 0)

    return None, 0


def process_usage_hook_payload(payload: dict[str, Any], runtime: str = "claude") -> dict[str, Any]:
    """Process one Claude Code Stop/SubagentStop hook JSON payload."""
    if runtime != "claude":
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
    transcript_path = Path(agent_transcript or main_transcript).expanduser() if (agent_transcript or main_transcript) else None
    if transcript_path is None or not transcript_path.exists():
        return {"recorded": False, "reason": "missing_transcript"}

    meta = infer_claude_transcript_meta(transcript_path)
    job_id, board_round = _resolve_job_for_hook(root, cwd, str(meta.get("text_sample") or ""))
    if not job_id:
        return {"recorded": False, "reason": "no_matching_job"}

    agent_type = str(payload.get("agent_type") or "").strip()
    is_subagent = bool(agent_transcript or agent_type or meta.get("agent_id"))
    if agent_type:
        eff_role = normalize_usage_role(agent_type)
    elif is_subagent:
        eff_role = normalize_usage_role(meta.get("inferred_role"), default="subagent")
    else:
        eff_role = "orchestrator"

    inferred_round = int(meta.get("inferred_round") or 0)
    eff_round = inferred_round if inferred_round > 0 else (0 if eff_role in ("spec_writer", "orchestrator") else board_round)

    turns = parse_claude_transcript(transcript_path, role_override=eff_role)
    if not turns:
        return {"recorded": False, "reason": "no_usage_turns", "job_id": job_id}

    records = aggregate_turns_to_records(
        turns,
        role=eff_role,
        round_num=eff_round,
        pricing_overrides=get_pricing_overrides(),
    )
    res = upsert_job_usage_records(root, job_id, records)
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
    try:
        raw = sys.stdin.read().strip()
        if not raw:
            return 0
        payload = json.loads(raw)
        if isinstance(payload, dict):
            process_usage_hook_payload(payload, runtime=runtime)
    except Exception:
        # Telemetry hooks must never interrupt the coding agent
        pass
    return 0
