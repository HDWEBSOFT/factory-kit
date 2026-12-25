"""Pi (`hd-agent`) JSONL session collector."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from functools import lru_cache
from pathlib import Path

from factory_kit.token_usage.models import (
    TokenTurn,
    normalize_usage_role,
    parse_iso_utc,
    timestamp_in_window,
)

_JOB_PATH_RE = re.compile(r"(?:\.worktrees|factory/jobs)/([A-Za-z0-9][A-Za-z0-9._-]*)")
_JOB_PHRASE_RE = re.compile(r"\bfactory\s+job\s+([A-Za-z0-9][A-Za-z0-9._-]*)", re.IGNORECASE)


def default_pi_sessions_dir() -> Path:
    env_dir = os.environ.get("PI_AGENT_DIR")
    if env_dir:
        return Path(env_dir).expanduser() / "sessions"
    return Path.home() / ".pi" / "agent" / "sessions"


def encode_pi_session_dir(cwd: Path | str) -> str:
    raw = str(Path(cwd).expanduser().resolve()).strip("/")
    return f"--{raw.replace('/', '-')}--"


def _norm_dir_key(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")


@lru_cache(maxsize=2048)
def _cached_pi_owner_job(
    path_str: str,
    mtime_ns: int,
    size: int,
    known_jobs: frozenset[str] | None,
) -> str:
    """Extract the explicit owner job ID from a Pi session's initial user prompt (never toolResult)."""
    path = Path(path_str)
    prompts: list[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 60 or len(prompts) >= 3:
                    break
                if '"user"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "message":
                    continue
                msg = entry.get("message")
                if not isinstance(msg, dict) or msg.get("role") != "user":
                    continue
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    prompts.append(content[:4000])
                elif isinstance(content, list):
                    parts = [
                        p.get("text", "")
                        for p in content
                        if isinstance(p, dict) and p.get("type") == "text"
                    ]
                    txt = "\n".join(p for p in parts if p.strip())
                    if txt:
                        prompts.append(txt[:4000])
    except OSError:
        return ""

    combined = "\n".join(prompts)
    if not combined:
        return ""
    for pattern in (_JOB_PATH_RE, _JOB_PHRASE_RE):
        for m in pattern.finditer(combined):
            cand = m.group(1).strip().rstrip(".,:;)'\"`")
            if cand and (known_jobs is None or cand in known_jobs):
                return cand
    if known_jobs:
        for jid in sorted(known_jobs, key=len, reverse=True):
            if jid in combined:
                return jid
    return ""


def _pi_session_matches_job(
    path: Path,
    job_id: str,
    *,
    known_jobs: frozenset[str] | None = None,
) -> bool:
    if not job_id:
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    owner = _cached_pi_owner_job(str(path.resolve()), st.st_mtime_ns, st.st_size, known_jobs)
    return owner == job_id


def parse_pi_session(
    path: Path,
    *,
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
) -> list[TokenTurn]:
    """Parse one Pi / hd-agent session JSONL file into deduplicated `TokenTurn`s."""
    if not path.exists() or not path.is_file():
        return []

    since_dt = parse_iso_utc(since_ts)
    until_dt = parse_iso_utc(until_ts)
    session_id = path.stem
    dedup: dict[str, TokenTurn] = {}
    seq = 0

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                if '"usage"' not in raw_line:
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "message":
                    continue
                msg = entry.get("message")
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue

                ts = str(entry.get("timestamp") or "") or None
                if not timestamp_in_window(ts, since_dt, until_dt):
                    continue

                model = str(msg.get("model") or "").strip()
                if not model:
                    continue
                provider = str(msg.get("provider") or "").strip()

                inp = max(0, int(usage.get("input") or usage.get("inputTokens") or 0))
                out = max(0, int(usage.get("output") or usage.get("outputTokens") or 0))
                cr = max(0, int(usage.get("cacheRead") or usage.get("cache_read") or 0))
                cw = max(0, int(usage.get("cacheWrite") or usage.get("cache_write") or 0))
                reasoning = max(0, int(usage.get("reasoning") or 0))
                if (inp + out + cr + cw) <= 0:
                    continue

                reported_cost: float | None = None
                cost_obj = usage.get("cost")
                if isinstance(cost_obj, dict) and isinstance(cost_obj.get("total"), (int, float)):
                    val = float(cost_obj["total"])
                    if val >= 0:
                        reported_cost = val

                seq += 1
                entry_id = str(entry.get("id") or f"pi-{seq}")
                turn_key = f"{session_id}|{entry_id}"
                dedup[turn_key] = TokenTurn(
                    runtime="pi",
                    model=model,
                    provider=provider,
                    session_id=session_id,
                    turn_key=turn_key,
                    timestamp=ts,
                    role=normalize_usage_role(role_override, default="") if role_override else "",
                    input_tokens=inp,
                    cache_write_tokens=cw,
                    cache_read_tokens=cr,
                    output_tokens=out,
                    reasoning_tokens=reasoning,
                    reported_cost_usd=reported_cost,
                )
    except OSError:
        return []

    return list(dedup.values())


def _matching_pi_dirs(sessions_dir: Path, cwds: list[Path]) -> list[Path]:
    try:
        if not sessions_dir.exists() or not sessions_dir.is_dir():
            return []
        children = sorted(sessions_dir.iterdir())
    except OSError:
        return []
    wanted_exact = {encode_pi_session_dir(c) for c in cwds}
    wanted_norm = {_norm_dir_key(str(c.expanduser().resolve())) for c in cwds}
    matched: list[Path] = []
    for child in children:
        try:
            if not child.is_dir():
                continue
        except OSError:
            continue
        if child.name in wanted_exact or _norm_dir_key(child.name) in wanted_norm:
            matched.append(child)
    return matched


def collect_pi_turns(
    *,
    worktree: Path | None = None,
    repo_root: Path | None = None,
    job_id: str | None = None,
    known_jobs: set[str] | frozenset[str] | None = None,
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
    pi_sessions_dir: Path | None = None,
) -> list[tuple[list[TokenTurn], str, int]]:
    """Collect Pi / hd-agent turns for matching worktree / repo_root sessions."""
    base_dir = pi_sessions_dir or default_pi_sessions_dir()
    try:
        if not base_dir.exists():
            return []
    except OSError:
        return []

    since_dt = parse_iso_utc(since_ts)
    min_mtime = (since_dt - dt.timedelta(minutes=5)).timestamp() if since_dt else None
    kj = frozenset(known_jobs) if known_jobs is not None else None
    results: list[tuple[list[TokenTurn], str, int]] = []
    seen_files: set[Path] = set()

    def _scan_dir(sdir: Path, *, require_job_mention: bool) -> None:
        for fpath in sorted(sdir.glob("*.jsonl")):
            resolved = fpath.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            try:
                st = fpath.stat()
            except OSError:
                continue
            if min_mtime is not None and st.st_mtime < min_mtime:
                continue
            if require_job_mention and not _pi_session_matches_job(fpath, job_id or "", known_jobs=kj):
                continue
            turns = parse_pi_session(
                fpath,
                since_ts=since_ts,
                until_ts=until_ts,
                role_override=role_override,
            )
            if not turns:
                continue
            eff_role = normalize_usage_role(role_override, default="orchestrator" if require_job_mention else "builder")
            results.append((turns, eff_role, 0))

    if worktree is not None:
        for sdir in _matching_pi_dirs(base_dir, [worktree]):
            _scan_dir(sdir, require_job_mention=False)

    if repo_root is not None and job_id:
        for sdir in _matching_pi_dirs(base_dir, [repo_root]):
            _scan_dir(sdir, require_job_mention=True)

    return results
