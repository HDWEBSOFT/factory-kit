"""Claude Code JSONL transcript collector (main sessions and subagents)."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from factory_kit.token_usage.models import (
    TokenTurn,
    normalize_usage_role,
    parse_iso_utc,
    timestamp_in_window,
)

# Priority 1: explicit role names or deliverable-write directives in a subagent's initial prompt.
# Checked before passive filename mentions so precedent paths in Context/Background never hijack the role.
_SUBAGENT_PROMPT_DIRECTIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bfactory-spec-writer\b|\bspec-writer\b|\bwrite the spec\b|\b(?:write|update|revise)\b[^\n]{0,80}\bspec\.md\b", re.IGNORECASE), "spec_writer"),
    (re.compile(r"\bfactory-builder\b|\bbuild factory job\b|\b(?:write|update|implement)\b[^\n]{0,80}\bbuild\.md\b", re.IGNORECASE), "builder"),
    (re.compile(r"\bfactory-security\b|\bsecurity review\b|\b(?:write|save)\b[^\n]{0,80}\breview-security\.md\b", re.IGNORECASE), "security"),
    (re.compile(r"\bfactory-uiux\b|\bui/?ux review\b|\b(?:write|save)\b[^\n]{0,80}\breview-uiux\.md\b", re.IGNORECASE), "uiux"),
    (re.compile(r"\bfactory-e2e\b|\be2e review\b|\b(?:write|save)\b[^\n]{0,80}\breview-e2e\.md\b", re.IGNORECASE), "e2e"),
    (re.compile(r"\bfactory-principal\b|\breview factory job\b|\b(?:write|save)\b[^\n]{0,80}\breview-principal\.md\b", re.IGNORECASE), "principal"),
)

# Priority 2: fallback artifact filenames checked on prompt header lines first, then full prompt.
_SUBAGENT_ARTIFACT_ROLE_HINTS: tuple[tuple[str, str], ...] = (
    ("review-security.md", "security"),
    ("review-uiux.md", "uiux"),
    ("review-e2e.md", "e2e"),
    ("review-principal.md", "principal"),
    ("spec.md", "spec_writer"),
    ("build.md", "builder"),
)

_EXPLICIT_ROUND_RE = re.compile(r"(?<![/\w-])round(?:\s*[:#]\s*|\s+)(\d+)\b", re.IGNORECASE)
_JOB_PLACEHOLDER_ROUND_RE = re.compile(r"\bJOB/round-(\d+)/", re.IGNORECASE)
_GENERIC_PATH_ROUND_RE = re.compile(r"(?<!\S)(?!jobs/[A-Za-z0-9._-]+/round-)[^\s]*/round-(\d+)/", re.IGNORECASE)
_JOB_PATH_RE = re.compile(r"(?:\.worktrees|factory/jobs)/([A-Za-z0-9][A-Za-z0-9._-]*)")
_JOB_PHRASE_RE = re.compile(r"\bfactory\s+job\s+([A-Za-z0-9][A-Za-z0-9._-]*)", re.IGNORECASE)
_SLASH_FACTORY_RE = re.compile(
    r"<command-name>/factory</command-name>\s*<command-args>([^<]*)</command-args>",
    re.IGNORECASE,
)
_FK_JOB_CMD_RE = re.compile(
    r"\bfactory-kit\b[^\n;|&]*?\b(?:init-job|transition|verify|set-review|close-round|risk-gate|"
    r"open-pr|dispatch|check-spec-gate|plan-review|plan-route|set-route|add-check|update-check|"
    r"verify-check|fail-check|verify-all)\b([^\n;|&]*)",
)
_JOB_ID_TOKEN_RE = re.compile(r"\b(\d{3,}-[a-z0-9][a-z0-9-]*)\b")


def default_claude_projects_dir() -> Path:
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(env_dir).expanduser() if env_dir else (Path.home() / ".claude")
    return base / "projects"


def encode_claude_project_dir(cwd: Path | str) -> str:
    raw = str(Path(cwd).expanduser().resolve())
    return re.sub(r"[^A-Za-z0-9_-]", "-", raw)


def _norm_path_key(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(raw).strip().lower()).strip("-")


def _clean_job_candidate(raw: str) -> str:
    return raw.strip().rstrip(".,:;)'\"`")


def _extract_job_id_from_text(text: str, *, known_jobs: frozenset[str] | None = None) -> str:
    """Extract an explicit factory job ID from a prompt or command string."""
    if not text:
        return ""
    for pattern in (_JOB_PATH_RE, _JOB_PHRASE_RE):
        for m in pattern.finditer(text):
            cand = _clean_job_candidate(m.group(1))
            if not cand:
                continue
            if known_jobs is None or cand in known_jobs:
                return cand
    if known_jobs:
        # Match longest known job ID first so prefixes don't shadow fuller IDs.
        for jid in sorted(known_jobs, key=len, reverse=True):
            if jid in text:
                return jid
    for m in _JOB_ID_TOKEN_RE.finditer(text):
        cand = _clean_job_candidate(m.group(1))
        if known_jobs is None or cand in known_jobs:
            return cand
    return ""


def _extract_user_text_only(entry: dict[str, Any]) -> str:
    """Return user prompt text from a JSONL user entry, excluding tool_result blocks."""
    if entry.get("type") != "user" or entry.get("isMeta"):
        return ""
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                txt = part.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        return "\n".join(parts)
    return ""


def _infer_role_from_prompt(prompt: str) -> str:
    for pattern, role_name in _SUBAGENT_PROMPT_DIRECTIVE_PATTERNS:
        if pattern.search(prompt):
            return role_name
    header_lines = [ln.strip() for ln in prompt.splitlines() if ln.strip()][:4]
    header_lower = "\n".join(header_lines).lower()
    for needle, role_name in _SUBAGENT_ARTIFACT_ROLE_HINTS:
        if needle in header_lower:
            return role_name
    lower = prompt.lower()
    for needle, role_name in _SUBAGENT_ARTIFACT_ROLE_HINTS:
        if needle in lower:
            return role_name
    return ""


def _infer_round_from_prompt(prompt: str, *, role: str = "", owner_job_id: str = "") -> int:
    """Infer round number from prompt directives or own-job paths, ignoring precedent job paths."""
    if role in ("spec_writer", "orchestrator"):
        return 0
    if not prompt:
        return 0
    m_exp = _EXPLICIT_ROUND_RE.search(prompt)
    if m_exp and m_exp.group(1).isdigit():
        return int(m_exp.group(1))
    m_job = _JOB_PLACEHOLDER_ROUND_RE.search(prompt)
    if m_job and m_job.group(1).isdigit():
        return int(m_job.group(1))
    if owner_job_id:
        m_own = re.search(rf"{re.escape(owner_job_id)}/round-(\d+)/", prompt, re.IGNORECASE)
        if m_own and m_own.group(1).isdigit():
            return int(m_own.group(1))
    else:
        m_gen = _GENERIC_PATH_ROUND_RE.search(prompt)
        if m_gen and m_gen.group(1).isdigit():
            return int(m_gen.group(1))
    return 0


def _read_sibling_agent_type(meta_path_str: str) -> str:
    if not meta_path_str:
        return ""
    try:
        data = json.loads(Path(meta_path_str).read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict):
            raw = data.get("agentType") or data.get("agent_type") or data.get("subagent_type") or ""
            return str(raw).strip()
    except (OSError, json.JSONDecodeError):
        pass
    return ""


@lru_cache(maxsize=4096)
def _cached_transcript_meta(
    path_str: str,
    mtime_ns: int,
    size: int,
    known_jobs: frozenset[str] | None,
    meta_path_str: str = "",
    meta_mtime_ns: int = 0,
    meta_size: int = 0,
) -> dict[str, Any]:
    path = Path(path_str)
    meta: dict[str, Any] = {
        "cwd": "",
        "session_id": path.stem,
        "agent_id": "",
        "agent_type": "",
        "inferred_role": "",
        "inferred_round": 0,
        "owner_job_id": "",
        "text_sample": "",
    }
    first_prompt = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 40 and first_prompt:
                    break
                if idx >= 80:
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
                if not first_prompt:
                    prompt_txt = _extract_user_text_only(entry)
                    if prompt_txt:
                        first_prompt = prompt_txt[:4000]
                        if meta["cwd"]:
                            break
    except OSError:
        return meta

    meta["text_sample"] = first_prompt
    if first_prompt:
        meta["owner_job_id"] = _extract_job_id_from_text(first_prompt, known_jobs=known_jobs)

    if not meta["owner_job_id"] and meta["cwd"]:
        cwd_norm = meta["cwd"].replace("\\", "/")
        m_cwd = _JOB_PATH_RE.search(cwd_norm)
        if m_cwd:
            cand = _clean_job_candidate(m_cwd.group(1))
            if known_jobs is None or cand in known_jobs:
                meta["owner_job_id"] = cand

    # Authoritative subagent role from sibling `agent-<id>.meta.json` when present.
    sibling_agent_type = _read_sibling_agent_type(meta_path_str)
    if sibling_agent_type:
        meta["agent_type"] = sibling_agent_type
        meta["inferred_role"] = normalize_usage_role(sibling_agent_type, default="")
    elif first_prompt:
        meta["inferred_role"] = _infer_role_from_prompt(first_prompt)

    if first_prompt:
        meta["inferred_round"] = _infer_round_from_prompt(
            first_prompt,
            role=meta["inferred_role"],
            owner_job_id=meta["owner_job_id"],
        )

    return meta


def infer_claude_transcript_meta(
    path: Path,
    *,
    known_jobs: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Inspect a Claude transcript's sibling meta, header & initial user prompt (excluding tool outputs)."""
    try:
        st = path.stat()
    except OSError:
        return {
            "cwd": "",
            "session_id": path.stem,
            "agent_id": "",
            "agent_type": "",
            "inferred_role": "",
            "inferred_round": 0,
            "owner_job_id": "",
            "text_sample": "",
        }
    meta_path_str = ""
    meta_mtime_ns = 0
    meta_size = 0
    sibling_meta = path.with_suffix(".meta.json")
    try:
        mst = sibling_meta.stat()
        meta_path_str = str(sibling_meta.resolve())
        meta_mtime_ns = mst.st_mtime_ns
        meta_size = mst.st_size
    except OSError:
        pass
    kj = frozenset(known_jobs) if known_jobs is not None else None
    return dict(
        _cached_transcript_meta(
            str(path.resolve()),
            st.st_mtime_ns,
            st.st_size,
            kj,
            meta_path_str,
            meta_mtime_ns,
            meta_size,
        )
    )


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
                turn = _parse_assistant_entry(
                    entry,
                    fallback_session=fallback_session,
                    since_dt=since_dt,
                    until_dt=until_dt,
                    role_override=role_override,
                )
                if turn is None:
                    continue
                _merge_streamed_turn(dedup, turn)
    except OSError:
        return []

    return list(dedup.values())


def _parse_assistant_entry(
    entry: dict[str, Any],
    *,
    fallback_session: str,
    since_dt: dt.datetime | None,
    until_dt: dt.datetime | None,
    role_override: str | None,
) -> TokenTurn | None:
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return None
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return None

    ts = str(entry.get("timestamp") or "") or None
    if not timestamp_in_window(ts, since_dt, until_dt):
        return None

    model = str(msg.get("model") or "").strip()
    if not model or model == "<synthetic>":
        return None

    session_id = str(entry.get("sessionId") or fallback_session).strip()
    agent_id = str(entry.get("agentId") or "").strip()
    msg_id = str(msg.get("id") or entry.get("requestId") or entry.get("uuid") or "").strip()
    if not msg_id:
        return None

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
    return TokenTurn(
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


def _merge_streamed_turn(dedup: dict[str, TokenTurn], turn: TokenTurn) -> None:
    prev = dedup.get(turn.turn_key)
    if prev is None:
        dedup[turn.turn_key] = turn
        return
    # Claude streams multiple assistant chunks sharing the same message.id; keep the max counts.
    prev.input_tokens = max(prev.input_tokens, turn.input_tokens)
    prev.cache_write_tokens = max(prev.cache_write_tokens, turn.cache_write_tokens)
    prev.cache_read_tokens = max(prev.cache_read_tokens, turn.cache_read_tokens)
    prev.output_tokens = max(prev.output_tokens, turn.output_tokens)
    prev.reasoning_tokens = max(prev.reasoning_tokens, turn.reasoning_tokens)
    if turn.timestamp and (not prev.timestamp or turn.timestamp > prev.timestamp):
        prev.timestamp = turn.timestamp


def _detect_job_signal_in_entry(
    entry: dict[str, Any],
    *,
    known_jobs: frozenset[str] | None,
) -> str:
    """Detect an explicit orchestrator job switch in a main-session JSONL entry.

    Only inspects user text prompts (excluding tool_result) and assistant tool_use
    inputs (`Agent`/`Task` prompts and mutating `factory-kit` bash commands). Never
    greps tool outputs (`board.json`, `ls`, `git diff`), preventing cross-job leaks.
    """
    etype = entry.get("type")
    if etype == "user":
        txt = _extract_user_text_only(entry)
        if not txt:
            return ""
        m_slash = _SLASH_FACTORY_RE.search(txt)
        if m_slash:
            return _extract_job_id_from_text(m_slash.group(1), known_jobs=known_jobs)
        # Only match explicit job path/phrase in regular user messages (avoid casual mentions)
        for pattern in (_JOB_PATH_RE, _JOB_PHRASE_RE):
            m = pattern.search(txt)
            if m:
                cand = _clean_job_candidate(m.group(1))
                if known_jobs is None or cand in known_jobs:
                    return cand
        return ""

    if etype == "assistant":
        msg = entry.get("message")
        if not isinstance(msg, dict):
            return ""
        content = msg.get("content")
        if not isinstance(content, list):
            return ""
        for blk in content:
            if not isinstance(blk, dict) or blk.get("type") != "tool_use":
                continue
            tname = str(blk.get("name") or "")
            inp = blk.get("input")
            if not isinstance(inp, dict):
                continue
            if tname in ("Agent", "Task"):
                prompt = str(inp.get("prompt") or "")
                jid = _extract_job_id_from_text(prompt, known_jobs=known_jobs)
                if jid:
                    return jid
            elif tname == "Bash":
                cmd = str(inp.get("command") or "")
                if "factory-kit" in cmd:
                    for m in _FK_JOB_CMD_RE.finditer(cmd):
                        jid = _extract_job_id_from_text(m.group(1), known_jobs=known_jobs)
                        if jid:
                            return jid
                # Shell variable assignment targeting a single job: e.g. J=079-legal-hold-... or J=factory/jobs/079-...
                m_var = re.search(
                    r"(?:^|[;\s])(?:J|I|JOB)=(?:[\"']?(?:[^\s\"']*factory/jobs/)?)([A-Za-z0-9][A-Za-z0-9._-]*)",
                    cmd,
                )
                if m_var:
                    cand = _clean_job_candidate(m_var.group(1))
                    if known_jobs is None or cand in known_jobs:
                        return cand
            elif tname in ("Write", "Edit"):
                fpath = str(inp.get("file_path") or "").replace("\\", "/")
                m_fp = _JOB_PATH_RE.search(fpath)
                if m_fp:
                    cand = _clean_job_candidate(m_fp.group(1))
                    if known_jobs is None or cand in known_jobs:
                        return cand
    return ""


@lru_cache(maxsize=2048)
def _cached_main_session_segments(
    path_str: str,
    mtime_ns: int,
    size: int,
    known_jobs: frozenset[str] | None,
) -> tuple[tuple[str, ...], str]:
    """Return `(ordered_mentioned_jobs, last_active_job)` for quick ownership checks."""
    path = Path(path_str)
    seen_order: list[str] = []
    seen_set: set[str] = set()
    active = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                if (
                    "factory" not in raw_line
                    and ".worktrees" not in raw_line
                    and '"tool_use"' not in raw_line
                ):
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                sig = _detect_job_signal_in_entry(entry, known_jobs=known_jobs)
                if sig:
                    active = sig
                    if sig not in seen_set:
                        seen_set.add(sig)
                        seen_order.append(sig)
    except OSError:
        return (), ""
    return tuple(seen_order), active


def parse_claude_main_session_for_job(
    path: Path,
    *,
    target_job_id: str,
    known_jobs: set[str] | frozenset[str] | None = None,
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
) -> list[TokenTurn]:
    """Parse a Claude main session attributing each turn to its single active job.

    Prevents any turn in a multi-job session from being double-counted across jobs.
    Leading setup turns before the first job signal (e.g. `/factory next` picking a
    backlog item) are attributed to the first job started in the session.
    """
    if not path.exists() or not path.is_file() or not target_job_id:
        return []

    kj = frozenset(known_jobs) if known_jobs is not None else None
    since_dt = parse_iso_utc(since_ts)
    until_dt = parse_iso_utc(until_ts)
    fallback_session = path.stem

    first_job = ""
    active_job = ""
    leading_turns: dict[str, TokenTurn] = {}
    job_turns: dict[str, dict[str, TokenTurn]] = {}

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue

                sig = _detect_job_signal_in_entry(entry, known_jobs=kj)
                if sig:
                    active_job = sig
                    if not first_job:
                        first_job = sig

                if entry.get("type") != "assistant":
                    continue

                turn = _parse_assistant_entry(
                    entry,
                    fallback_session=fallback_session,
                    since_dt=since_dt,
                    until_dt=until_dt,
                    role_override=role_override,
                )
                if turn is None:
                    continue
                if active_job:
                    bucket = job_turns.setdefault(active_job, {})
                    _merge_streamed_turn(bucket, turn)
                else:
                    _merge_streamed_turn(leading_turns, turn)
    except OSError:
        return []

    if first_job and leading_turns:
        bucket = job_turns.setdefault(first_job, {})
        for t in leading_turns.values():
            _merge_streamed_turn(bucket, t)

    return list((job_turns.get(target_job_id) or {}).values())


def resolve_main_session_owner_jobs(
    main_path: Path,
    *,
    known_jobs: set[str] | frozenset[str] | None = None,
) -> tuple[set[str], str]:
    """Return `(owner_job_ids, last_active_job)` for a main Claude session.

    Uses child subagent initial prompts as the primary authoritative signal:
    if a session spawned subagents for exactly one job, that single job owns
    the entire session (ignoring accidental mentions of sibling jobs).
    """
    kj = frozenset(known_jobs) if known_jobs is not None else None
    sub_owners: set[str] = set()
    sub_dir = main_path.parent / main_path.stem / "subagents"
    try:
        if sub_dir.exists() and sub_dir.is_dir():
            for af in sorted(sub_dir.glob("*.jsonl")):
                meta = infer_claude_transcript_meta(af, known_jobs=kj)
                if meta.get("owner_job_id"):
                    sub_owners.add(str(meta["owner_job_id"]))
    except OSError:
        pass

    if len(sub_owners) == 1:
        sole = next(iter(sub_owners))
        return sub_owners, sole

    try:
        st = main_path.stat()
    except OSError:
        return sub_owners, ""

    mentioned, last_active = _cached_main_session_segments(
        str(main_path.resolve()),
        st.st_mtime_ns,
        st.st_size,
        kj,
    )
    combined = set(sub_owners) | set(mentioned)
    if not last_active and len(combined) == 1:
        last_active = next(iter(combined))
    return combined, last_active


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
    known_jobs: set[str] | frozenset[str] | None = None,
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
    claude_projects_dir: Path | None = None,
) -> list[tuple[list[TokenTurn], str, int]]:
    """Collect Claude Code turns grouped as `(turns, inferred_role, inferred_round)`.

    - Worktree-scoped directories (`worktree`): all sessions inside match the job unconditionally.
    - Repo-root directories (`repo_root`):
      * Subagents are matched strictly by their initial user prompt's `owner_job_id`
        (falling back to parent session's sole owner only when no job ID is in the prompt).
      * Main sessions with a single subagent owner belong exclusively to that job;
        multi-job or 0-subagent sessions are attributed turn-by-turn to the active job.
    """
    base_dir = claude_projects_dir or default_claude_projects_dir()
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

    def _scan_worktree_dir(pdir: Path) -> None:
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
                meta = infer_claude_transcript_meta(fpath, known_jobs=kj)
                eff_role = normalize_usage_role(meta.get("inferred_role"), default="subagent")
                eff_round = int(meta.get("inferred_round") or 0)
            else:
                eff_role = "builder"
                eff_round = 0
            results.append((turns, eff_role, eff_round))

    def _scan_repo_root_dir(pdir: Path, target_job: str) -> None:
        # 1. Scan subagents first (strictly by initial prompt owner_job_id)
        sub_owners_by_session: dict[str, set[str]] = {}
        unowned_subagents: list[tuple[Path, str, dict[str, Any]]] = []
        for fpath in sorted(pdir.glob("*/subagents/*.jsonl")):
            resolved = fpath.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            parent_sid = fpath.parent.parent.name
            meta = infer_claude_transcript_meta(fpath, known_jobs=kj)
            owner = str(meta.get("owner_job_id") or "")
            if owner:
                sub_owners_by_session.setdefault(parent_sid, set()).add(owner)
                if owner != target_job:
                    continue
                # Exclusively owned by target_job: do not clip turns with imprecise board timestamps
                turns = parse_claude_transcript(
                    fpath,
                    since_ts=None,
                    until_ts=None,
                    role_override=role_override,
                )
                if not turns:
                    continue
                if role_override:
                    eff_role = normalize_usage_role(role_override)
                    eff_round = 0
                else:
                    eff_role = normalize_usage_role(meta.get("inferred_role"), default="subagent")
                    eff_round = int(meta.get("inferred_round") or 0)
                results.append((turns, eff_role, eff_round))
            else:
                unowned_subagents.append((fpath, parent_sid, meta))

        # 2. Scan main sessions (single-owner exclusive vs turn-level multi-job split)
        sole_owner_sessions: set[str] = set()
        for fpath in sorted(pdir.glob("*.jsonl")):
            resolved = fpath.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            sid = fpath.stem
            sub_owners = sub_owners_by_session.get(sid, set())

            if len(sub_owners) == 1:
                sole_owner = next(iter(sub_owners))
                if sole_owner != target_job:
                    continue
                sole_owner_sessions.add(sid)
                turns = parse_claude_transcript(
                    fpath,
                    since_ts=None,
                    until_ts=None,
                    role_override=role_override or "orchestrator",
                )
            elif len(sub_owners) > 1:
                if target_job not in sub_owners:
                    continue
                turns = parse_claude_main_session_for_job(
                    fpath,
                    target_job_id=target_job,
                    known_jobs=kj,
                    since_ts=None,
                    until_ts=None,
                    role_override=role_override or "orchestrator",
                )
            else:
                # 0 subagents: quick cached check for explicit orchestrator commands
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                if min_mtime is not None and st.st_mtime < min_mtime:
                    continue
                mentioned, _last = _cached_main_session_segments(
                    str(resolved),
                    st.st_mtime_ns,
                    st.st_size,
                    kj,
                )
                if target_job not in mentioned:
                    continue
                if len(mentioned) == 1:
                    sole_owner_sessions.add(sid)
                    turns = parse_claude_transcript(
                        fpath,
                        since_ts=since_ts,
                        until_ts=until_ts,
                        role_override=role_override or "orchestrator",
                    )
                else:
                    turns = parse_claude_main_session_for_job(
                        fpath,
                        target_job_id=target_job,
                        known_jobs=kj,
                        since_ts=since_ts,
                        until_ts=until_ts,
                        role_override=role_override or "orchestrator",
                    )

            if not turns:
                continue
            eff_role = normalize_usage_role(role_override, default="orchestrator")
            results.append((turns, eff_role, 0))

        # 3. Attach helper subagents without explicit job ID ONLY if parent session solely owns target_job
        for fpath, parent_sid, meta in unowned_subagents:
            if parent_sid not in sole_owner_sessions:
                continue
            turns = parse_claude_transcript(
                fpath,
                since_ts=None,
                until_ts=None,
                role_override=role_override,
            )
            if not turns:
                continue
            eff_role = (
                normalize_usage_role(role_override)
                if role_override
                else normalize_usage_role(meta.get("inferred_role"), default="subagent")
            )
            eff_round = 0 if role_override else int(meta.get("inferred_round") or 0)
            results.append((turns, eff_role, eff_round))

    if worktree is not None:
        for pdir in _matching_project_dirs(base_dir, [worktree]):
            _scan_worktree_dir(pdir)

    if repo_root is not None and job_id:
        for pdir in _matching_project_dirs(base_dir, [repo_root]):
            _scan_repo_root_dir(pdir, job_id)

    return results
