"""Remote worker token usage collection via `hc exec --on <machine> -- factory-kit usage-scan`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import HerdrError, exec_remote
from factory_kit.config import get_pricing_overrides
from factory_kit.token_usage.agy import collect_agy_turns
from factory_kit.token_usage.claude import collect_claude_turns
from factory_kit.token_usage.codex import collect_codex_turns
from factory_kit.token_usage.models import (
    UsageRecord,
    aggregate_turns_to_records,
    normalize_usage_role,
)
from factory_kit.token_usage.pi import collect_pi_turns
from factory_kit.token_usage.store import _pad_window, upsert_job_usage_records


def scan_local_dispatch_usage(
    *,
    runtime_kind: str,
    cwd: Path,
    role: str,
    round_num: int,
    job_id: str | None = None,
    since_ts: str | None = None,
    until_ts: str | None = None,
    claude_projects_dir: Path | None = None,
    codex_sessions_dir: Path | None = None,
    pi_sessions_dir: Path | None = None,
    agy_brain_dirs: list[Path] | None = None,
) -> list[UsageRecord]:
    """Scan local runtime transcripts for a single dispatch without requiring `board.json`."""
    kind = str(runtime_kind or "").strip().lower()
    norm_role = normalize_usage_role(role)
    eff_round = 0 if norm_role in ("spec_writer", "orchestrator") else int(round_num or 0)
    resolved_cwd = cwd.expanduser().resolve()
    known = frozenset({job_id}) if job_id else None
    overrides = get_pricing_overrides()

    if kind == "claude":
        groups = collect_claude_turns(
            worktree=resolved_cwd,
            repo_root=None,
            job_id=job_id,
            known_jobs=known,
            since_ts=since_ts,
            until_ts=until_ts,
            role_override=norm_role,
            claude_projects_dir=claude_projects_dir,
        )
    elif kind == "codex":
        groups = collect_codex_turns(
            worktree=resolved_cwd,
            repo_root=None,
            job_id=job_id,
            known_jobs=known,
            since_ts=since_ts,
            until_ts=until_ts,
            role_override=norm_role,
            codex_sessions_dir=codex_sessions_dir,
        )
    elif kind == "pi":
        groups = collect_pi_turns(
            worktree=resolved_cwd,
            repo_root=None,
            job_id=job_id,
            known_jobs=known,
            since_ts=since_ts,
            until_ts=until_ts,
            role_override=norm_role,
            pi_sessions_dir=pi_sessions_dir,
        )
    elif kind == "agy":
        groups = collect_agy_turns(
            worktree=resolved_cwd,
            repo_root=None,
            job_id=job_id,
            known_jobs=known,
            since_ts=since_ts,
            until_ts=until_ts,
            role_override=norm_role,
            agy_brain_dirs=agy_brain_dirs,
        )
    else:
        groups = []

    records: list[UsageRecord] = []
    for turns, eff_role, _rnd in groups:
        records.extend(
            aggregate_turns_to_records(
                turns,
                role=eff_role or norm_role,
                round_num=eff_round,
                pricing_overrides=overrides,
            )
        )
    return records


def _extract_json_object(stdout: str) -> dict[str, Any] | None:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def collect_remote_dispatch_usage(
    root: Path,
    job_id: str,
    *,
    machine_info: dict[str, Any],
    runtime_kind: str,
    role: str,
    round_num: int,
    remote_cwd: str,
    started_at: str | None,
    finished_at: str | None,
) -> dict[str, Any] | None:
    """Query `factory-kit usage-scan` on a remote `hc` machine and persist usage locally."""
    kind = str(runtime_kind or "").strip().lower()
    if kind not in ("claude", "codex", "pi", "agy"):
        return None

    hc_machine = str(machine_info.get("hc_machine") or "").strip()
    fk_bin = str(machine_info.get("factory_kit_bin") or "factory-kit").strip() or "factory-kit"
    if not hc_machine or not remote_cwd:
        return None

    since_ts, until_ts = _pad_window(started_at, finished_at)
    cmd = [
        fk_bin,
        "usage-scan",
        "--kind",
        kind,
        "--cwd",
        remote_cwd,
        "--role",
        normalize_usage_role(role),
        "--round",
        str(int(round_num or 0)),
        "--job-id",
        job_id,
    ]
    if since_ts:
        cmd.extend(["--since", since_ts])
    if until_ts:
        cmd.extend(["--until", until_ts])

    try:
        res = exec_remote(hc_machine, cmd, timeout=30.0)
    except HerdrError:
        return None
    if not res.get("ok"):
        return None

    payload = _extract_json_object(str(res.get("stdout") or ""))
    if not payload or not isinstance(payload.get("records"), list):
        return None

    records = [
        UsageRecord.from_dict(raw)
        for raw in payload["records"]
        if isinstance(raw, dict) and raw.get("record_key")
    ]
    if not records:
        return None

    return upsert_job_usage_records(root, job_id, records, prefer_new_metadata=True)
