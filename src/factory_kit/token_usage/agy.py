"""Antigravity (App, CLI `agy`, and IDE) JSONL transcript collector."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from factory_kit.token_usage.claude import (
    _FK_JOB_CMD_RE,
    _JOB_PATH_RE,
    _JOB_PHRASE_RE,
    _clean_job_candidate,
    _extract_job_id_from_text,
    _infer_role_from_prompt,
    _infer_round_from_prompt,
)
from factory_kit.token_usage.models import (
    TokenTurn,
    normalize_usage_role,
    parse_iso_utc,
    timestamp_in_window,
)

_SENDER_RE = re.compile(r"\bsender=([A-Za-z0-9_-]+)\b")
_CREATED_SUBAGENT_CONV_RE = re.compile(r'"conversationId"\s*:\s*"([^"]+)"')
_CREATED_SUBAGENT_WS_RE = re.compile(r'"workspaceUris"\s*:\s*\[([^\]]*)\]', re.DOTALL)
_FILE_URI_RE = re.compile(r'"file://([^"]+)"')
_INIT_JOB_SLUG_RE = re.compile(r"\binit-job\b[^\n;|&]*?--slug\s+(?:[\"']?)([A-Za-z0-9][A-Za-z0-9._-]*)")
_GIT_WORKTREE_ADD_RE = re.compile(
    r"\bgit\b[^\n;|&]*\bworktree\s+add\b[^\n;|&]*\.worktrees/([A-Za-z0-9][A-Za-z0-9._-]*)"
)
_SLASH_AGY_FACTORY_RE = re.compile(
    r"/(?:factory-kit:)?factory\s+([^\n<]+)",
    re.IGNORECASE,
)
_ROOT_OR_JOB_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:ROOT|JOB|Worktree)\s*[:=]\s*([^\n]+)",
    re.IGNORECASE,
)


def default_agy_brain_dirs() -> list[Path]:
    """Return Antigravity brain directories for App, CLI (`agy`), and IDE."""
    env_dirs = os.environ.get("ANTIGRAVITY_BRAIN_DIRS")
    if env_dirs is not None:
        return [Path(p).expanduser() for p in env_dirs.split(os.pathsep) if p.strip()]
    base = Path.home() / ".gemini"
    return [
        base / "antigravity" / "brain",
        base / "antigravity-cli" / "brain",
        base / "antigravity-ide" / "brain",
    ]


def _unquote_arg(val: Any) -> str:
    if val is None:
        return ""
    if not isinstance(val, str):
        return str(val)
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            parsed = json.loads(s)
            if isinstance(parsed, str):
                return parsed
        except json.JSONDecodeError:
            return s[1:-1]
    return s


def _provider_for_model(model: str) -> str:
    low = str(model or "").strip().lower()
    if low.startswith("claude"):
        return "anthropic"
    if low.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "openai"
    if low.startswith("gemini"):
        return "google"
    if low.startswith("deepseek"):
        return "deepseek"
    return "antigravity"


def _conv_id_from_transcript_path(path: Path) -> str:
    """Extract conversation UUID from `<brain>/<conv-id>/.system_generated/logs/transcript.jsonl`."""
    try:
        resolved = path.expanduser().resolve()
        if resolved.parent.name == "logs" and resolved.parent.parent.name == ".system_generated":
            return resolved.parent.parent.parent.name
    except OSError:
        pass
    return path.stem


def _sibling_transcript_path(transcript_path: Path, other_conv_id: str) -> Path | None:
    if not other_conv_id:
        return None
    try:
        resolved = transcript_path.expanduser().resolve()
        if resolved.parent.name == "logs" and resolved.parent.parent.name == ".system_generated":
            brain_dir = resolved.parent.parent.parent.parent
            cand = brain_dir / other_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
            if cand.exists():
                return cand
    except OSError:
        pass
    return None


def _extract_repo_paths_from_prompt(prompt: str) -> tuple[str, ...]:
    paths: list[str] = []
    seen: set[str] = set()
    for m in _ROOT_OR_JOB_LINE_RE.finditer(prompt):
        raw = m.group(1).strip().strip("`'\"")
        if not raw or not raw.startswith("/"):
            continue
        norm = raw.replace("\\", "/")
        for marker in ("/factory/jobs/", "/.worktrees/"):
            if marker in norm:
                norm = norm.split(marker, 1)[0]
                break
        norm = norm.rstrip("/")
        if norm and norm not in seen:
            seen.add(norm)
            paths.append(norm)
    return tuple(paths)


@lru_cache(maxsize=512)
def _cached_parent_subagent_map(
    parent_path_str: str,
    mtime_ns: int,
    size: int,
) -> dict[str, dict[str, str]]:
    """Map child `conversationId -> {type_name, role_label, prompt, workspace}` from a parent transcript."""
    path = Path(parent_path_str)
    mapping: dict[str, dict[str, str]] = {}
    pending_calls: list[dict[str, str] | None] = []
    unmatched_invokes: list[dict[str, str]] = []

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                if '"invoke_subagent"' not in raw_line and "Created the following subagent" not in raw_line:
                    # Keep positional alignment when a PLANNER_RESPONSE had mixed tool_calls
                    if pending_calls and '"GENERIC"' in raw_line:
                        try:
                            entry = json.loads(raw_line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(entry, dict) and entry.get("type") == "GENERIC":
                            popped = pending_calls.pop(0)
                            if popped is not None:
                                unmatched_invokes.append(popped)
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                etype = entry.get("type")
                if etype == "PLANNER_RESPONSE":
                    tcs = entry.get("tool_calls") or []
                    if isinstance(tcs, list):
                        for tc in tcs:
                            if not isinstance(tc, dict):
                                continue
                            if tc.get("name") == "invoke_subagent":
                                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                                pending_calls.append(
                                    {
                                        "type_name": _unquote_arg(args.get("TypeName")),
                                        "role_label": _unquote_arg(args.get("Role")),
                                        "prompt": _unquote_arg(args.get("Prompt"))[:4000],
                                    }
                                )
                            elif pending_calls or any(
                                isinstance(x, dict) and x.get("name") == "invoke_subagent" for x in tcs
                            ):
                                pending_calls.append(None)
                elif etype == "GENERIC":
                    content = str(entry.get("content") or "")
                    info: dict[str, str] | None = None
                    if pending_calls:
                        info = pending_calls.pop(0)
                    if "Created the following subagent" in content:
                        m_cid = _CREATED_SUBAGENT_CONV_RE.search(content)
                        if m_cid:
                            cid = m_cid.group(1).strip()
                            if info is None and unmatched_invokes:
                                info = unmatched_invokes.pop(0)
                            ws_val = ""
                            m_ws = _CREATED_SUBAGENT_WS_RE.search(content)
                            if m_ws:
                                m_uri = _FILE_URI_RE.search(m_ws.group(1))
                                if m_uri:
                                    ws_val = m_uri.group(1).rstrip("/")
                            rec = dict(info or {"type_name": "", "role_label": "", "prompt": ""})
                            rec["workspace"] = ws_val
                            mapping[cid] = rec
                    elif info is not None:
                        unmatched_invokes.append(info)
    except OSError:
        return mapping

    return mapping


def _lookup_parent_subagent_info(transcript_path: Path, parent_id: str, child_id: str) -> dict[str, str]:
    parent_path = _sibling_transcript_path(transcript_path, parent_id)
    if parent_path is None:
        return {}
    try:
        st = parent_path.stat()
    except OSError:
        return {}
    mapping = _cached_parent_subagent_map(str(parent_path.resolve()), st.st_mtime_ns, st.st_size)
    return dict(mapping.get(child_id) or {})


@lru_cache(maxsize=4096)
def _cached_agy_transcript_meta(
    path_str: str,
    mtime_ns: int,
    size: int,
    known_jobs: frozenset[str] | None,
) -> dict[str, Any]:
    path = Path(path_str)
    conv_id = _conv_id_from_transcript_path(path)
    meta: dict[str, Any] = {
        "conv_id": conv_id,
        "is_subagent": False,
        "parent_session_id": "",
        "agent_type": "",
        "inferred_role": "",
        "inferred_round": 0,
        "owner_job_id": "",
        "repo_paths": (),
        "text_sample": "",
    }
    first_entry: dict[str, Any] | None = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 5:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    first_entry = obj
                    break
    except OSError:
        return meta

    if not first_entry:
        return meta

    etype = str(first_entry.get("type") or "")
    content = str(first_entry.get("content") or "")
    if etype == "SYSTEM_MESSAGE" and "sender=" in content:
        m_sender = _SENDER_RE.search(content)
        parent_id = m_sender.group(1).strip() if m_sender else ""
        if parent_id:
            meta["is_subagent"] = True
            meta["parent_session_id"] = parent_id
            # Extract content payload after `content=` inside the system message envelope.
            prompt_text = content
            marker = "content="
            idx_c = content.find(marker)
            if idx_c != -1:
                prompt_text = content[idx_c + len(marker) :]
            end_tag = prompt_text.rfind("</SYSTEM_MESSAGE>")
            if end_tag != -1:
                prompt_text = prompt_text[:end_tag]
            prompt_text = prompt_text.strip()[:4000]
            meta["text_sample"] = prompt_text

            parent_info = _lookup_parent_subagent_info(path, parent_id, conv_id)
            effective_prompt = prompt_text or str(parent_info.get("prompt") or "")
            meta["owner_job_id"] = _extract_job_id_from_text(effective_prompt, known_jobs=known_jobs)

            repo_paths = list(_extract_repo_paths_from_prompt(effective_prompt))
            ws = str(parent_info.get("workspace") or "").strip().rstrip("/")
            if ws and ws not in repo_paths:
                repo_paths.append(ws)
            meta["repo_paths"] = tuple(repo_paths)

            raw_type = str(parent_info.get("type_name") or "").strip()
            if raw_type:
                meta["agent_type"] = raw_type
                meta["inferred_role"] = normalize_usage_role(raw_type, default="")
            elif effective_prompt:
                meta["inferred_role"] = _infer_role_from_prompt(effective_prompt)

            if effective_prompt:
                meta["inferred_round"] = _infer_round_from_prompt(
                    effective_prompt,
                    role=meta["inferred_role"],
                    owner_job_id=meta["owner_job_id"],
                )
            return meta

    meta["inferred_role"] = "orchestrator"
    meta["inferred_round"] = 0
    meta["text_sample"] = content[:1000]
    return meta


def infer_agy_transcript_meta(
    path: Path,
    *,
    known_jobs: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Inspect an Antigravity transcript's header and parent subagent link."""
    try:
        st = path.stat()
    except OSError:
        return {
            "conv_id": _conv_id_from_transcript_path(path),
            "is_subagent": False,
            "parent_session_id": "",
            "agent_type": "",
            "inferred_role": "",
            "inferred_round": 0,
            "owner_job_id": "",
            "repo_paths": (),
            "text_sample": "",
        }
    kj = frozenset(known_jobs) if known_jobs is not None else None
    return dict(_cached_agy_transcript_meta(str(path.resolve()), st.st_mtime_ns, st.st_size, kj))


def _slug_to_job_map(known_jobs: frozenset[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not known_jobs:
        return out
    for jid in sorted(known_jobs):
        if "-" in jid:
            prefix, rest = jid.split("-", 1)
            if prefix.isdigit() and rest:
                out[rest] = jid
    return out


def _detect_agy_job_signal_in_step(
    entry: dict[str, Any],
    *,
    known_jobs: frozenset[str] | None,
    slug_map: dict[str, str],
) -> str:
    """Detect an explicit orchestrator job switch in a main Antigravity transcript step."""
    etype = entry.get("type")
    if etype == "USER_INPUT":
        txt = str(entry.get("content") or "")
        if not txt:
            return ""
        m_slash = _SLASH_AGY_FACTORY_RE.search(txt)
        if m_slash:
            jid = _extract_job_id_from_text(m_slash.group(1), known_jobs=known_jobs)
            if jid:
                return jid
        for pattern in (_JOB_PATH_RE, _JOB_PHRASE_RE):
            m = pattern.search(txt)
            if m:
                cand = _clean_job_candidate(m.group(1))
                if known_jobs is None or cand in known_jobs:
                    return cand
        return ""

    if etype == "PLANNER_RESPONSE":
        tcs = entry.get("tool_calls")
        if not isinstance(tcs, list):
            return ""
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            tname = str(tc.get("name") or "")
            args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
            if tname == "invoke_subagent":
                prompt = _unquote_arg(args.get("Prompt"))
                jid = _extract_job_id_from_text(prompt, known_jobs=known_jobs)
                if jid:
                    return jid
            elif tname == "run_command":
                cmd = _unquote_arg(args.get("CommandLine"))
                if "factory-kit" in cmd:
                    for m in _FK_JOB_CMD_RE.finditer(cmd):
                        jid = _extract_job_id_from_text(m.group(1), known_jobs=known_jobs)
                        if jid:
                            return jid
                    m_slug = _INIT_JOB_SLUG_RE.search(cmd)
                    if m_slug:
                        slug = _clean_job_candidate(m_slug.group(1))
                        if slug in slug_map:
                            return slug_map[slug]
                m_wt = _GIT_WORKTREE_ADD_RE.search(cmd.replace("\\", "/"))
                if m_wt:
                    cand = _clean_job_candidate(m_wt.group(1))
                    if known_jobs is None or cand in known_jobs:
                        return cand
            elif tname in ("write_file", "edit_file"):
                fpath = _unquote_arg(args.get("Path")).replace("\\", "/")
                m_fp = _JOB_PATH_RE.search(fpath)
                if m_fp:
                    cand = _clean_job_candidate(m_fp.group(1))
                    if known_jobs is None or cand in known_jobs:
                        return cand
    return ""


def _parse_planner_step(
    entry: dict[str, Any],
    *,
    session_id: str,
    agent_id: str,
    since_dt: dt.datetime | None,
    until_dt: dt.datetime | None,
    role_override: str | None,
) -> TokenTurn | None:
    if entry.get("type") != "PLANNER_RESPONSE":
        return None
    ts = str(entry.get("created_at") or "") or None
    if not timestamp_in_window(ts, since_dt, until_dt):
        return None

    model = str(entry.get("model") or "").strip()
    if not model:
        return None

    inp = max(0, int(entry.get("input_tokens") or 0))
    cr = max(0, int(entry.get("cache_read_tokens") or 0))
    cw = max(0, int(entry.get("cache_write_tokens") or 0))
    out = max(0, int(entry.get("output_tokens") or 0))
    thinking = max(0, int(entry.get("thinking_tokens") or entry.get("reasoning_tokens") or 0))
    if (inp + cr + cw + out) <= 0:
        return None

    step_idx = entry.get("step_index")
    turn_id = str(step_idx) if step_idx is not None else str(ts or "0")
    turn_key = f"{session_id}|{agent_id}|agy|{turn_id}"
    return TokenTurn(
        runtime="agy",
        model=model,
        provider=_provider_for_model(model),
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


def _merge_agy_turn(dedup: dict[str, TokenTurn], turn: TokenTurn) -> None:
    prev = dedup.get(turn.turn_key)
    if prev is None:
        dedup[turn.turn_key] = turn
        return
    prev.input_tokens = max(prev.input_tokens, turn.input_tokens)
    prev.cache_write_tokens = max(prev.cache_write_tokens, turn.cache_write_tokens)
    prev.cache_read_tokens = max(prev.cache_read_tokens, turn.cache_read_tokens)
    prev.output_tokens = max(prev.output_tokens, turn.output_tokens)
    prev.reasoning_tokens = max(prev.reasoning_tokens, turn.reasoning_tokens)
    if turn.timestamp and (not prev.timestamp or turn.timestamp > prev.timestamp):
        prev.timestamp = turn.timestamp


def parse_agy_transcript(
    path: Path,
    *,
    session_id_override: str | None = None,
    agent_id_override: str = "",
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
) -> list[TokenTurn]:
    """Parse one Antigravity `transcript.jsonl` into deduplicated `TokenTurn`s."""
    if not path.exists() or not path.is_file():
        return []

    conv_id = _conv_id_from_transcript_path(path)
    eff_session = str(session_id_override or conv_id).strip() or conv_id
    eff_agent = str(agent_id_override or "").strip()
    since_dt = parse_iso_utc(since_ts)
    until_dt = parse_iso_utc(until_ts)
    dedup: dict[str, TokenTurn] = {}

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                if '"PLANNER_RESPONSE"' not in raw_line:
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                turn = _parse_planner_step(
                    entry,
                    session_id=eff_session,
                    agent_id=eff_agent,
                    since_dt=since_dt,
                    until_dt=until_dt,
                    role_override=role_override,
                )
                if turn is not None:
                    _merge_agy_turn(dedup, turn)
    except OSError:
        return []

    return list(dedup.values())


@lru_cache(maxsize=1024)
def _cached_agy_main_session_segments(
    path_str: str,
    mtime_ns: int,
    size: int,
    known_jobs: frozenset[str] | None,
) -> tuple[tuple[str, ...], str, tuple[str, ...]]:
    """Return `(mentioned_jobs, last_active_job, mentioned_roots)` for quick main-session filtering."""
    path = Path(path_str)
    slug_map = _slug_to_job_map(known_jobs)
    seen_order: list[str] = []
    seen_set: set[str] = set()
    active = ""
    roots: list[str] = []
    seen_roots: set[str] = set()

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                if (
                    "factory" not in raw_line
                    and ".worktrees" not in raw_line
                    and '"invoke_subagent"' not in raw_line
                ):
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                sig = _detect_agy_job_signal_in_step(entry, known_jobs=known_jobs, slug_map=slug_map)
                if sig:
                    active = sig
                    if sig not in seen_set:
                        seen_set.add(sig)
                        seen_order.append(sig)
                # Extract repo roots from tool_call paths/prompts mentioning factory/ or .worktrees/
                if entry.get("type") == "PLANNER_RESPONSE":
                    for tc in entry.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                        for val in args.values():
                            s = _unquote_arg(val).replace("\\", "/")
                            for m in re.finditer(r"(/[^\s\"'`]+?)(?:/factory/jobs/|/\.worktrees/|/factory/)", s):
                                r = m.group(1).rstrip("/")
                                if r and r not in seen_roots:
                                    seen_roots.add(r)
                                    roots.append(r)
    except OSError:
        return (), "", ()

    return tuple(seen_order), active, tuple(roots)


def resolve_agy_main_session_owner_jobs(
    main_path: Path,
    *,
    known_jobs: set[str] | frozenset[str] | None = None,
) -> tuple[set[str], str]:
    """Return `(owner_job_ids, last_active_job)` for a main Antigravity transcript."""
    try:
        st = main_path.stat()
    except OSError:
        return set(), ""
    kj = frozenset(known_jobs) if known_jobs is not None else None
    mentioned, last_active, _roots = _cached_agy_main_session_segments(
        str(main_path.resolve()),
        st.st_mtime_ns,
        st.st_size,
        kj,
    )
    return set(mentioned), last_active


def parse_agy_main_session_for_job(
    path: Path,
    *,
    target_job_id: str,
    known_jobs: set[str] | frozenset[str] | None = None,
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
) -> list[TokenTurn]:
    """Parse an Antigravity main transcript attributing each turn strictly to its active job.

    Pre-factory turns before the first job signal only attach to `first_job` when they fall
    within `[since_ts, until_ts]`, preventing earlier unrelated chat in the same conversation
    from inflating the job's orchestrator token count.
    """
    if not path.exists() or not path.is_file() or not target_job_id:
        return []

    kj = frozenset(known_jobs) if known_jobs is not None else None
    slug_map = _slug_to_job_map(kj)
    since_dt = parse_iso_utc(since_ts)
    until_dt = parse_iso_utc(until_ts)
    conv_id = _conv_id_from_transcript_path(path)

    first_job = ""
    active_job = ""
    leading_turns: dict[str, TokenTurn] = {}
    job_turns: dict[str, dict[str, TokenTurn]] = {}

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                if '"PLANNER_RESPONSE"' not in raw_line and '"USER_INPUT"' not in raw_line:
                    continue
                try:
                    entry = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue

                sig = _detect_agy_job_signal_in_step(entry, known_jobs=kj, slug_map=slug_map)
                if sig:
                    active_job = sig
                    if not first_job:
                        first_job = sig

                if entry.get("type") != "PLANNER_RESPONSE":
                    continue

                # Once active_job is explicitly set, only apply upper bound (or full window for leading turns).
                turn = _parse_planner_step(
                    entry,
                    session_id=conv_id,
                    agent_id="",
                    since_dt=None if active_job else since_dt,
                    until_dt=until_dt,
                    role_override=role_override or "orchestrator",
                )
                if turn is None:
                    continue
                if active_job:
                    bucket = job_turns.setdefault(active_job, {})
                    _merge_agy_turn(bucket, turn)
                else:
                    _merge_agy_turn(leading_turns, turn)
    except OSError:
        return []

    if first_job and leading_turns:
        bucket = job_turns.setdefault(first_job, {})
        for t in leading_turns.values():
            _merge_agy_turn(bucket, t)

    return list((job_turns.get(target_job_id) or {}).values())


def _path_set_matches_root(paths: tuple[str, ...], repo_root: Path | None) -> bool:
    if repo_root is None or not paths:
        return True
    try:
        resolved_root = str(repo_root.expanduser().resolve()).rstrip("/")
    except OSError:
        resolved_root = str(repo_root).rstrip("/")
    for p in paths:
        norm = str(p).rstrip("/")
        if norm == resolved_root or norm.startswith(resolved_root + "/"):
            return True
    return False


def collect_agy_turns(
    *,
    worktree: Path | None = None,
    repo_root: Path | None = None,
    job_id: str | None = None,
    known_jobs: set[str] | frozenset[str] | None = None,
    since_ts: str | None = None,
    until_ts: str | None = None,
    role_override: str | None = None,
    agy_brain_dirs: list[Path] | None = None,
) -> list[tuple[list[TokenTurn], str, int]]:
    """Collect Antigravity App/CLI/IDE orchestrator and subagent turns for one job."""
    if not job_id:
        return []

    brain_dirs = agy_brain_dirs if agy_brain_dirs is not None else default_agy_brain_dirs()
    since_dt = parse_iso_utc(since_ts)
    min_mtime = (since_dt - dt.timedelta(minutes=5)).timestamp() if since_dt else None
    kj = frozenset(known_jobs) if known_jobs is not None else None
    target_root = repo_root or (worktree.parent.parent if worktree and worktree.parent.name == ".worktrees" else None)

    results: list[tuple[list[TokenTurn], str, int]] = []
    seen_files: set[Path] = set()

    for bdir in brain_dirs:
        try:
            if not bdir.exists() or not bdir.is_dir():
                continue
            children = sorted(bdir.iterdir())
        except OSError:
            continue

        for conv_dir in children:
            tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                st = tpath.stat()
            except OSError:
                continue
            if min_mtime is not None and st.st_mtime < min_mtime:
                continue
            resolved = tpath.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)

            meta = infer_agy_transcript_meta(tpath, known_jobs=kj)
            if meta["is_subagent"]:
                if meta.get("owner_job_id") != job_id:
                    continue
                if not _path_set_matches_root(meta.get("repo_paths") or (), target_root):
                    continue
                eff_role = (
                    normalize_usage_role(role_override)
                    if role_override
                    else normalize_usage_role(meta.get("inferred_role"), default="subagent")
                )
                eff_round = (
                    0
                    if (role_override or eff_role in ("spec_writer", "orchestrator"))
                    else int(meta.get("inferred_round") or 0)
                )
                turns = parse_agy_transcript(
                    tpath,
                    session_id_override=meta.get("parent_session_id") or meta["conv_id"],
                    agent_id_override=meta["conv_id"],
                    since_ts=None,
                    until_ts=None,
                    role_override=eff_role,
                )
                if turns:
                    results.append((turns, eff_role, eff_round))
            else:
                mentioned, _last, roots = _cached_agy_main_session_segments(
                    str(resolved),
                    st.st_mtime_ns,
                    st.st_size,
                    kj,
                )
                if job_id not in mentioned:
                    continue
                if not _path_set_matches_root(roots, target_root):
                    continue
                eff_role = normalize_usage_role(role_override, default="orchestrator")
                turns = parse_agy_main_session_for_job(
                    tpath,
                    target_job_id=job_id,
                    known_jobs=kj,
                    since_ts=since_ts,
                    until_ts=until_ts,
                    role_override=eff_role,
                )
                if turns:
                    results.append((turns, eff_role, 0))

    return results
