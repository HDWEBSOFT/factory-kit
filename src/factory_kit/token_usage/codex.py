"""Codex CLI rollout JSONL session collector."""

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


def default_codex_sessions_dir() -> Path:
    env_dir = os.environ.get("CODEX_HOME")
    base = Path(env_dir).expanduser() if env_dir else (Path.home() / ".codex")
    return base / "sessions"


def _read_codex_session_meta(path: Path) -> tuple[str, str]:
    """Return `(session_id, cwd)` from the header of a Codex rollout JSONL file."""
    session_id = path.stem
    cwd = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 10:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict) and entry.get("type") == "session_meta":
                    pl = entry.get("payload")
                    if isinstance(pl, dict):
                        sid = str(pl.get("id") or pl.get("session_id") or "").strip()
                        if sid:
                            session_id = sid
                        cwd = str(pl.get("cwd") or "").strip()
                        break
    except OSError:
        pass
    return session_id, cwd


@lru_cache(maxsize=2048)
def _cached_codex_owner_job(
    path_str: str,
    mtime_ns: int,
    size: int,
    known_jobs: frozenset[str] | None,
) -> str:
    """Extract the explicit owner job ID from the session's initial user prompt (never tool outputs)."""
    path = Path(path_str)
    prompts: list[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 80 or len(prompts) >= 3:
                    break
                if '"user"' not in line and '"user_message"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                etype = entry.get("type")
                payload = entry.get("payload")
                if not isinstance(payload, dict):
                    continue
                if etype == "event_msg" and payload.get("type") == "user_message":
                    msg_txt = payload.get("message") or payload.get("text")
                    if isinstance(msg_txt, str) and msg_txt.strip():
                        prompts.append(msg_txt[:4000])
                elif etype == "response_item" and payload.get("role") == "user":
                    content = payload.get("content")
                    if isinstance(content, str) and content.strip():
                        prompts.append(content[:4000])
                    elif isinstance(content, list):
                        parts = [
                            p.get("text", "")
                            for p in content
                            if isinstance(p, dict) and p.get("type") in ("input_text", "text")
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


def _codex_session_matches_job(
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
    owner = _cached_codex_owner_job(str(path.resolve()), st.st_mtime_ns, st.st_size, known_jobs)
    return owner == job_id


def parse_codex_rollout(
    path: Path,
    *,
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
) -> list[TokenTurn]:
    """Parse one Codex rollout JSONL file into deduplicated per-turn `TokenTurn` deltas."""
    if not path.exists() or not path.is_file():
        return []

    since_dt = parse_iso_utc(since_ts)
    until_dt = parse_iso_utc(until_ts)
    session_id, _cwd = _read_codex_session_meta(path)
    active_model = "codex-unknown"
    prev_total: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0)
    turns: list[TokenTurn] = []
    seq = 0

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                if '"turn_context"' not in raw_line and '"token_count"' not in raw_line:
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue

                etype = entry.get("type")
                payload = entry.get("payload")
                if not isinstance(payload, dict):
                    continue

                if etype == "turn_context":
                    m = str(payload.get("model") or "").strip()
                    if m:
                        active_model = m
                    continue

                if etype != "event_msg" or payload.get("type") != "token_count":
                    continue

                info = payload.get("info")
                if not isinstance(info, dict):
                    continue

                tot = info.get("total_token_usage")
                last = info.get("last_token_usage")
                if isinstance(tot, dict):
                    cur = (
                        max(0, int(tot.get("input_tokens") or 0)),
                        max(0, int(tot.get("cached_input_tokens") or 0)),
                        max(0, int(tot.get("cache_write_input_tokens") or 0)),
                        max(0, int(tot.get("output_tokens") or 0)),
                        max(0, int(tot.get("reasoning_output_tokens") or 0)),
                    )
                    if cur == prev_total:
                        continue
                    # Compute incremental delta against cumulative session total; handles duplicate pings cleanly.
                    if all(c >= p for c, p in zip(cur, prev_total, strict=True)):
                        d_inp_total = cur[0] - prev_total[0]
                        d_cached = cur[1] - prev_total[1]
                        d_cache_write = cur[2] - prev_total[2]
                        d_out = cur[3] - prev_total[3]
                        d_reasoning = cur[4] - prev_total[4]
                    else:
                        # Session total reset; fall back to current snapshot
                        d_inp_total, d_cached, d_cache_write, d_out, d_reasoning = cur
                    prev_total = cur
                elif isinstance(last, dict):
                    d_inp_total = max(0, int(last.get("input_tokens") or 0))
                    d_cached = max(0, int(last.get("cached_input_tokens") or 0))
                    d_cache_write = max(0, int(last.get("cache_write_input_tokens") or 0))
                    d_out = max(0, int(last.get("output_tokens") or 0))
                    d_reasoning = max(0, int(last.get("reasoning_output_tokens") or 0))
                else:
                    continue

                # OpenAI/Codex `input_tokens` includes `cached_input_tokens`.
                uncached_inp = max(0, d_inp_total - d_cached)
                if (uncached_inp + d_cached + d_cache_write + d_out) <= 0:
                    continue

                ts = str(entry.get("timestamp") or "") or None
                if not timestamp_in_window(ts, since_dt, until_dt):
                    continue

                seq += 1
                turns.append(
                    TokenTurn(
                        runtime="codex",
                        model=active_model,
                        provider="openai",
                        session_id=session_id,
                        turn_key=f"{session_id}|codex|{seq}",
                        timestamp=ts,
                        role=normalize_usage_role(role_override, default="") if role_override else "",
                        input_tokens=uncached_inp,
                        cache_write_tokens=d_cache_write,
                        cache_read_tokens=d_cached,
                        output_tokens=d_out,
                        reasoning_tokens=d_reasoning,
                    )
                )
    except OSError:
        return []

    return turns


def _iter_candidate_rollouts(
    sessions_dir: Path,
    since_dt: dt.datetime | None,
    until_dt: dt.datetime | None,
) -> list[Path]:
    try:
        if not sessions_dir.exists():
            return []
        candidates = sorted(sessions_dir.rglob("*.jsonl"))
    except OSError:
        return []
    min_mtime = (since_dt - dt.timedelta(minutes=5)).timestamp() if since_dt else None
    found: list[Path] = []
    for p in candidates:
        try:
            st = p.stat()
        except OSError:
            continue
        if min_mtime is not None and st.st_mtime < min_mtime:
            continue
        if until_dt is not None:
            # Skip files clearly created long after the window by inspecting filename YYYY-MM-DD if present
            pass
        found.append(p)
    return found


def _path_matches(cwd_str: str, target: Path) -> bool:
    if not cwd_str:
        return False
    try:
        return Path(cwd_str).expanduser().resolve() == target.expanduser().resolve()
    except OSError:
        return cwd_str.rstrip("/") == str(target).rstrip("/")


def collect_codex_turns(
    *,
    worktree: Path | None = None,
    repo_root: Path | None = None,
    job_id: str | None = None,
    known_jobs: set[str] | frozenset[str] | None = None,
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
    codex_sessions_dir: Path | None = None,
) -> list[tuple[list[TokenTurn], str, int]]:
    """Collect Codex turns for matching worktree / repo_root sessions."""
    base_dir = codex_sessions_dir or default_codex_sessions_dir()
    try:
        if not base_dir.exists():
            return []
    except OSError:
        return []

    since_dt = parse_iso_utc(since_ts)
    until_dt = parse_iso_utc(until_ts)
    kj = frozenset(known_jobs) if known_jobs is not None else None
    results: list[tuple[list[TokenTurn], str, int]] = []

    for fpath in _iter_candidate_rollouts(base_dir, since_dt, until_dt):
        _sid, cwd_str = _read_codex_session_meta(fpath)
        if not cwd_str:
            continue
        matched_wt = worktree is not None and _path_matches(cwd_str, worktree)
        matched_root = repo_root is not None and _path_matches(cwd_str, repo_root)
        if not matched_wt and not matched_root:
            continue
        if matched_root and not matched_wt:
            if not job_id or not _codex_session_matches_job(fpath, job_id, known_jobs=kj):
                continue
        turns = parse_codex_rollout(
            fpath,
            since_ts=since_ts,
            until_ts=until_ts,
            role_override=role_override,
        )
        if not turns:
            continue
        eff_role = normalize_usage_role(role_override, default="builder" if matched_wt else "orchestrator")
        results.append((turns, eff_role, 0))

    return results
