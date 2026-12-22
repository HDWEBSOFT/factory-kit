"""Shared Claude Code & Antigravity PreToolUse guardrail hook."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

READONLY_AGENTS = {
    "factory-spec-writer",
    "factory-principal",
    "factory-security",
    "factory-uiux",
    "factory-e2e",
}

WRITE_TOOLS = {
    "Write",
    "Edit",
    "MultiEdit",
    "NotebookEdit",
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}
READ_TOOLS = {"Read", "read_file", "view_file"}
SHELL_TOOLS = {"Bash", "run_command"}

SESSION_INSPECT_CMDS = {
    "cat",
    "less",
    "more",
    "head",
    "tail",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "jq",
    "sed",
    "awk",
    "bat",
    "strings",
    "base64",
    "cp",
    "mv",
    "python",
    "python3",
    "node",
}


def _block(msg: str) -> int:
    print(f"[factory-guard] Blocked: {msg}", file=sys.stderr)
    return 2


def _norm_path(raw: str, cwd: str | None) -> str:
    if not raw:
        return ""
    p = Path(raw)
    if not p.is_absolute() and cwd:
        p = Path(cwd) / p
    try:
        resolved = os.path.normpath(str(p))
    except OSError:
        resolved = raw
    return resolved.replace("\\", "/")


def _extract_file_path(tool_input: dict[str, Any]) -> str:
    for key in ("file_path", "path", "target_file", "Path", "TargetFile", "AbsolutePath"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_command(tool_input: dict[str, Any]) -> str:
    for key in ("command", "CommandLine", "commandLine"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _is_inside_factory_jobs(norm_path: str) -> bool:
    return "/factory/jobs/" in f"/{norm_path.lstrip('/')}"


def _is_protected_state_file(norm_path: str) -> str | None:
    padded = f"/{norm_path.lstrip('/')}"
    if padded.endswith("/factory/board.json"):
        return "factory/board.json"
    if padded.endswith("/factory/app.lock"):
        return "factory/app.lock"
    return None


def _is_session_path(norm_path: str) -> bool:
    padded = f"/{norm_path.lstrip('/')}"
    return "/factory/sessions/" in padded or padded.endswith("/factory/sessions")


def _has_factory_context(cwd: str | None, norm_path: str, cmd: str) -> bool:
    if norm_path and ("/factory/" in f"/{norm_path.lstrip('/')}" or "/.worktrees/" in norm_path):
        return True
    if "factory/" in cmd or ".worktrees/" in cmd:
        return True
    if cwd:
        cur = Path(cwd).resolve()
        for parent in (cur, *cur.parents):
            if (parent / "factory" / "board.json").exists() or (parent / "factory" / "config.json").exists():
                return True
            if (parent / ".git").exists():
                break
    return False


def _repo_has_factory(target: Path) -> bool:
    try:
        cur = target.expanduser().resolve()
    except OSError:
        cur = target
    norm = f"/{str(cur).replace(os.sep, '/').lstrip('/')}"
    in_worktree = "/.worktrees/" in norm
    for parent in (cur, *cur.parents):
        if (parent / "factory" / "board.json").exists() or (parent / "factory" / "config.json").exists():
            return True
        if not in_worktree and (parent / ".git").exists():
            break
    return False


def _extract_git_c_dir(tokens: list[str], push_idx: int, cwd: str | None) -> Path | None:
    target: Path | None = None
    i = 0
    while i < push_idx:
        tok = tokens[i]
        if tok == "-C" and i + 1 < push_idx:
            raw = tokens[i + 1]
            p = Path(raw).expanduser()
            target = (Path(cwd) / p) if (not p.is_absolute() and cwd) else p
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            raw = tok[2:]
            p = Path(raw).expanduser()
            target = (Path(cwd) / p) if (not p.is_absolute() and cwd) else p
        i += 1
    return target


def _check_bash(cmd: str, cwd: str | None = None) -> str | None:
    if not cmd:
        return None

    if re.search(r"\bgit\b[\s\S]*\bpush\b", cmd):
        for segment in re.split(r"&&|\|\||;|\n", cmd):
            if not re.search(r"\bgit\b.*\bpush\b", segment):
                continue
            try:
                tokens = shlex.split(segment)
            except ValueError:
                tokens = segment.split()
            if "push" in tokens:
                push_idx = tokens.index("push")
                target_dir = _extract_git_c_dir(tokens, push_idx, cwd) or (Path(cwd) if cwd else None)
                if target_dir is not None and not _repo_has_factory(target_dir):
                    continue
                tail = [t for t in tokens[push_idx + 1 :] if not t.startswith("-")]
                for ref in tail[1:]:
                    target = ref.split(":")[-1]
                    if target in ("dev", "refs/heads/dev", "main", "refs/heads/main"):
                        return (
                            f"Direct git push to '{target}' is forbidden. "
                            "Push only factory/<job-id> and open a PR."
                        )
                if len(tail) == 1 and tail[0] in ("dev", "refs/heads/dev", "main", "refs/heads/main"):
                    return f"Direct git push to '{tail[0]}' is forbidden."

    if "factory/sessions" in cmd:
        for segment in re.split(r"&&|\|\||;|\n|\|", cmd):
            if "factory/sessions" not in segment:
                continue
            try:
                tokens = shlex.split(segment)
            except ValueError:
                tokens = segment.split()
            if not tokens:
                continue
            base_cmd = Path(tokens[0]).name
            if base_cmd in SESSION_INSPECT_CMDS:
                return "Reading/inspecting factory/sessions/ is forbidden."
            for tok in tokens:
                if "factory/sessions" in tok and not (
                    "--storage-state" in segment
                    or "--out" in segment
                    or "check-evidence-ready" in segment
                    or "auth-refresh" in segment
                ):
                    return "Direct shell access to factory/sessions/ is forbidden outside evidence/auth-refresh flags."

    if ("factory/board.json" in cmd or "factory/app.lock" in cmd) and not (
        "factory/cli.py" in cmd or "factory-kit" in cmd or "test_cli.py" in cmd
    ):
        for redirect in (">", ">>", "tee ", "rm ", "mv ", "cp ", "sed -i", "python", "node"):
            if redirect in cmd:
                return "Mutate board.json/app.lock only via factory-kit or factory/cli.py."

    return None


def evaluate_payload(payload: dict[str, Any]) -> tuple[int, str | None]:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        tool_name = str(tool_call.get("name") or "")
        tool_input = tool_call.get("args") or {}
    else:
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    cwd = payload.get("cwd")
    if not cwd and isinstance(payload.get("workspacePaths"), list) and payload["workspacePaths"]:
        cwd = payload["workspacePaths"][0]
    agent_type = str(payload.get("agent_type") or payload.get("subagent_type") or "").strip()

    raw_path = _extract_file_path(tool_input)
    norm_path = _norm_path(raw_path, str(cwd) if cwd else None)
    cmd = _extract_command(tool_input)

    # Only enforce inside repos managed by factory-kit / factory/, or when a factory-* subagent runs
    if agent_type not in READONLY_AGENTS and not _has_factory_context(str(cwd) if cwd else None, norm_path, cmd):
        return 0, None

    if tool_name in WRITE_TOOLS:
        protected = _is_protected_state_file(norm_path)
        if protected:
            return 2, f"Direct edits to {protected} are forbidden. Use factory-kit / factory/cli.py."
        if _is_session_path(norm_path):
            return 2, "Writing to factory/sessions/ is forbidden outside auth-refresh."
        if agent_type in READONLY_AGENTS and not _is_inside_factory_jobs(norm_path):
            return 2, f"Read-only agent '{agent_type}' may only write inside factory/jobs/<job-id>/."

    if tool_name in READ_TOOLS and _is_session_path(norm_path):
        return 2, "Reading factory/sessions/ files is forbidden."

    if tool_name in SHELL_TOOLS:
        reason = _check_bash(cmd, cwd=str(cwd) if cwd else None)
        if reason:
            return 2, reason

    return 0, None


def run_guard_stdin(runtime: str = "auto") -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            if runtime == "antigravity":
                print("{}")
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        if runtime == "antigravity":
            print("{}")
        return 0

    eff_runtime = (
        "antigravity"
        if runtime == "antigravity" or (runtime == "auto" and isinstance(payload.get("toolCall"), dict))
        else "claude"
    )
    code, msg = evaluate_payload(payload)
    if eff_runtime == "antigravity":
        if code != 0 and msg:
            print(json.dumps({"decision": "deny", "reason": msg}))
        else:
            print("{}")
        return 0

    if code != 0 and msg:
        return _block(msg)
    return 0
