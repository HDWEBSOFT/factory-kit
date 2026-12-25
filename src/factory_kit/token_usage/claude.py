"""Claude Code JSONL transcript collector (main sessions and subagents)."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any

from factory_kit.token_usage.models import (
    TokenTurn,
    normalize_usage_role,
    parse_iso_utc,
    timestamp_in_window,
)

_SUBAGENT_ROLE_HINTS: tuple[tuple[str, str], ...] = (
    ("review-principal.md", "principal"),
    ("factory-principal", "principal"),
    ("review-security.md", "security"),
    ("factory-security", "security"),
    ("review-uiux.md", "uiux"),
    ("factory-uiux", "uiux"),
    ("review-e2e.md", "e2e"),
    ("factory-e2e", "e2e"),
    ("build.md", "builder"),
    ("factory-builder", "builder"),
    ("spec.md", "spec_writer"),
    ("factory-spec-writer", "spec_writer"),
)

_ROUND_RE = re.compile(r"(?:round[-_ ]?(\d+)|/round-(\d+)/)", re.IGNORECASE)


def default_claude_projects_dir() -> Path:
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(env_dir).expanduser() if env_dir else (Path.home() / ".claude")
    return base / "projects"


def encode_claude_project_dir(cwd: Path | str) -> str:
    raw = str(Path(cwd).expanduser().resolve())
    return re.sub(r"[^A-Za-z0-9_-]", "-", raw)


def _norm_path_key(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(raw).strip().lower()).strip("-")


def infer_claude_transcript_meta(path: Path) -> dict[str, Any]:
    """Quickly inspect early lines of a Claude transcript for cwd, session_id, agent_id, job mentions, and role."""
    meta: dict[str, Any] = {
        "cwd": "",
        "session_id": path.stem,
        "agent_id": "",
        "inferred_role": "",
        "inferred_round": 0,
        "text_sample": "",
    }
    if not path.exists() or not path.is_file():
        return meta

    chunks: list[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 40:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                if not meta["cwd"] and isinstance(entry.get("cwd"), str):
                    meta["cwd"] = entry["cwd"]
                if isinstance(entry.get("sessionId"), str) and entry["sessionId"]:
                    meta["session_id"] = entry["sessionId"]
                if isinstance(entry.get("agentId"), str) and entry["agentId"]:
                    meta["agent_id"] = entry["agentId"]
                if entry.get("type") == "user":
                    msg = entry.get("message")
                    if isinstance(msg, dict):
                        content = msg.get("content")
                        if isinstance(content, str):
                            chunks.append(content[:2000])
                        elif isinstance(content, list):
                            for part in content[:4]:
                                if isinstance(part, dict) and isinstance(part.get("text"), str):
                                    chunks.append(part["text"][:2000])
    except OSError:
        return meta

    sample = "\n".join(chunks)
    meta["text_sample"] = sample
    lower = sample.lower()
    for needle, role_name in _SUBAGENT_ROLE_HINTS:
        if needle in lower:
            meta["inferred_role"] = role_name
            break
    m_round = _ROUND_RE.search(sample)
    if m_round:
        grp = m_round.group(1) or m_round.group(2)
        if grp and grp.isdigit():
            meta["inferred_round"] = int(grp)
    return meta


def parse_claude_transcript(
    path: Path,
    *,
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
) -> list[TokenTurn]:
    """Parse one Claude Code session or subagent JSONL file into deduplicated `TokenTurn`s."""
    if not path.exists() or not path.is_file():
        return []

    since_dt = parse_iso_utc(since_ts)
    until_dt = parse_iso_utc(until_ts)
    dedup: dict[str, TokenTurn] = {}
    fallback_session = path.stem

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                if '"usage"' not in raw_line:
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "assistant":
                    continue
                msg = entry.get("message")
                if not isinstance(msg, dict):
                    continue
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue

                ts = str(entry.get("timestamp") or "") or None
                if not timestamp_in_window(ts, since_dt, until_dt):
                    continue

                model = str(msg.get("model") or "").strip()
                if not model or model == "<synthetic>":
                    continue

                session_id = str(entry.get("sessionId") or fallback_session).strip()
                agent_id = str(entry.get("agentId") or "").strip()
                msg_id = str(msg.get("id") or entry.get("requestId") or entry.get("uuid") or "").strip()
                if not msg_id:
                    continue

                inp = max(0, int(usage.get("input_tokens") or 0))
                cw = max(0, int(usage.get("cache_creation_input_tokens") or 0))
                cr = max(0, int(usage.get("cache_read_input_tokens") or 0))
                out = max(0, int(usage.get("output_tokens") or 0))
                out_details = usage.get("output_tokens_details")
                thinking = (
                    max(0, int(out_details.get("thinking_tokens") or 0))
                    if isinstance(out_details, dict)
                    else 0
                )

                turn_key = f"{session_id}|{agent_id}|{msg_id}"
                prev = dedup.get(turn_key)
                if prev is None:
                    dedup[turn_key] = TokenTurn(
                        runtime="claude",
                        model=model,
                        provider="anthropic",
                        session_id=session_id,
                        agent_id=agent_id,
                        turn_key=turn_key,
                        timestamp=ts,
                        role=normalize_usage_role(role_override, default="") if role_override else "",
                        input_tokens=inp,
                        cache_write_tokens=cw,
                        cache_read_tokens=cr,
                        output_tokens=out,
                        reasoning_tokens=thinking,
                    )
                else:
                    # Claude streams multiple assistant chunks sharing the same message.id; keep the max counts.
                    prev.input_tokens = max(prev.input_tokens, inp)
                    prev.cache_write_tokens = max(prev.cache_write_tokens, cw)
                    prev.cache_read_tokens = max(prev.cache_read_tokens, cr)
                    prev.output_tokens = max(prev.output_tokens, out)
                    prev.reasoning_tokens = max(prev.reasoning_tokens, thinking)
                    if ts and (not prev.timestamp or ts > prev.timestamp):
                        prev.timestamp = ts
    except OSError:
        return []

    return list(dedup.values())


def _file_mentions_job(path: Path, job_id: str) -> bool:
    if not job_id:
        return False
    needles = (
        f"factory/jobs/{job_id}",
        f".worktrees/{job_id}",
        f"factory/{job_id}",
        job_id,
    )
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                for n in needles:
                    if n in line:
                        return True
    except OSError:
        return False
    return False


def _matching_project_dirs(projects_dir: Path, cwds: list[Path]) -> list[Path]:
    try:
        if not projects_dir.exists() or not projects_dir.is_dir():
            return []
        children = sorted(projects_dir.iterdir())
    except OSError:
        return []
    wanted_exact = {encode_claude_project_dir(c) for c in cwds}
    wanted_norm = {_norm_path_key(str(c.expanduser().resolve())) for c in cwds}
    matched: list[Path] = []
    for child in children:
        try:
            if not child.is_dir():
                continue
        except OSError:
            continue
        if child.name in wanted_exact or _norm_path_key(child.name) in wanted_norm:
            matched.append(child)
    return matched


def collect_claude_turns(
    *,
    worktree: Path | None = None,
    repo_root: Path | None = None,
    job_id: str | None = None,
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
    claude_projects_dir: Path | None = None,
) -> list[tuple[list[TokenTurn], str, int]]:
    """Collect Claude Code turns grouped as `(turns, inferred_role, inferred_round)`.

    - Worktree-scoped directories (`worktree`): all sessions inside match the job unconditionally.
    - Repo-root directories (`repo_root`): only sessions/subagents that reference `job_id` are included.
    """
    base_dir = claude_projects_dir or default_claude_projects_dir()
    try:
        if not base_dir.exists():
            return []
    except OSError:
        return []

    since_dt = parse_iso_utc(since_ts)
    min_mtime = (since_dt - dt.timedelta(minutes=5)).timestamp() if since_dt else None

    results: list[tuple[list[TokenTurn], str, int]] = []
    seen_files: set[Path] = set()

    def _scan_dir(pdir: Path, *, require_job_mention: bool) -> None:
        # Top-level sessions + nested subagent transcripts
        candidates = list(pdir.glob("*.jsonl")) + list(pdir.glob("*/subagents/*.jsonl"))
        for fpath in sorted(candidates):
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
            if require_job_mention and not _file_mentions_job(fpath, job_id or ""):
                continue

            turns = parse_claude_transcript(
                fpath,
                since_ts=since_ts,
                until_ts=until_ts,
                role_override=role_override,
            )
            if not turns:
                continue
            is_subagent = fpath.parent.name == "subagents"
            if role_override:
                eff_role = normalize_usage_role(role_override)
                eff_round = 0
            elif is_subagent:
                meta = infer_claude_transcript_meta(fpath)
                eff_role = normalize_usage_role(meta.get("inferred_role"), default="subagent")
                eff_round = int(meta.get("inferred_round") or 0)
            else:
                eff_role = "orchestrator" if require_job_mention else "builder"
                eff_round = 0
            results.append((turns, eff_role, eff_round))

    if worktree is not None:
        for pdir in _matching_project_dirs(base_dir, [worktree]):
            _scan_dir(pdir, require_job_mention=False)

    if repo_root is not None and job_id:
        for pdir in _matching_project_dirs(base_dir, [repo_root]):
            _scan_dir(pdir, require_job_mention=True)

    return results
