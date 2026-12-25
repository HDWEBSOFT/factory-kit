"""Multi-runtime role routing and Herdr (`hc`) worker dispatch for Factory Kit (Phase 1)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import posixpath
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import (
    HerdrError,
    exec_remote,
    get_terminal,
    job_terminal_name,
    kill_terminal,
    notify,
    read_agent_output,
    read_remote_file,
    remote_path_exists,
    resolve_herdr_backend,
    send_terminal_text,
    spawn_worker_terminal,
    wait_terminal,
    write_remote_file,
)
from factory_kit.config import (
    detect_project,
    get_dispatch_config,
    get_home_dir,
    get_runtimes_config,
    load_repo_policy,
    load_routing_config,
    utc_now_iso,
)
from factory_kit.ingest import RepoBoardStore, atomic_write_text
from factory_kit.remote import (
    check_remote_machine,
    pull_builder_commits_from_remote,
    resolve_remote_machine,
    sync_worktree_to_remote,
)

VALID_ROLES: tuple[str, ...] = (
    "spec_writer",
    "builder",
    "principal",
    "security",
    "uiux",
    "e2e",
)

ROLE_ALIASES: dict[str, str] = {
    "spec": "spec_writer",
    "spec-writer": "spec_writer",
    "spec_writer": "spec_writer",
    "builder": "builder",
    "principal": "principal",
    "security": "security",
    "uiux": "uiux",
    "ui-ux": "uiux",
    "e2e": "e2e",
}

ROLE_TEMPLATES: dict[str, str] = {
    "spec_writer": "factory-spec-writer.md",
    "builder": "factory-builder.md",
    "principal": "factory-principal.md",
    "security": "factory-security.md",
    "uiux": "factory-uiux.md",
    "e2e": "factory-e2e.md",
}

REVIEW_ROLES: frozenset[str] = frozenset({"principal", "security", "uiux", "e2e"})


def normalize_role(raw: str) -> str:
    key = str(raw or "").strip().lower()
    if key in ROLE_ALIASES:
        return ROLE_ALIASES[key]
    raise ValueError(f"Unknown role '{raw}'. Valid roles: {', '.join(VALID_ROLES)}")


def parse_route_overrides(raw_specs: list[str] | None) -> dict[str, str]:
    """Parse `--route role=runtime[,role2=runtime2]` specifications."""
    overrides: dict[str, str] = {}
    if not raw_specs:
        return overrides
    for spec in raw_specs:
        for chunk in str(spec).split(","):
            item = chunk.strip()
            if not item:
                continue
            if "=" not in item:
                raise ValueError(f"Invalid --route entry '{item}'; expected role=runtime (e.g. principal=codex)")
            raw_role, raw_rt = item.split("=", 1)
            role = normalize_role(raw_role)
            runtime = raw_rt.strip()
            if not runtime:
                raise ValueError(f"Empty runtime for role '{role}' in --route '{item}'")
            overrides[role] = runtime
    return overrides


def _find_local_binary(exe: str) -> str | None:
    if not exe:
        return None
    found = shutil.which(exe)
    if found:
        return found
    for base in (
        Path(exe).expanduser(),
        Path.home() / ".local" / "bin" / exe,
        Path.home() / ".bun" / "bin" / exe,
        Path("/opt/homebrew/bin") / exe,
        Path("/usr/local/bin") / exe,
    ):
        try:
            if base.is_absolute() and base.exists() and os.access(base, os.X_OK):
                return str(base)
        except OSError:
            continue
    return None


def _file_sha256(path: Path) -> str | None:
    if not path.exists() or not path.is_file():
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _git_head_sha(worktree: Path) -> str | None:
    if not worktree.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def target_output_path(job_dir: Path, role: str, round_num: int) -> Path:
    norm = normalize_role(role)
    if norm == "spec_writer":
        return job_dir / "spec.md"
    if norm == "builder":
        return job_dir / "build.md"
    rnd = max(1, int(round_num or 1))
    return job_dir / f"round-{rnd}" / f"review-{norm}.md"


def validate_role_output(role: str, output_path: Path) -> tuple[bool, str]:
    """Validate that the worker produced a structurally valid output artifact."""
    norm = normalize_role(role)
    if not output_path.exists() or not output_path.is_file():
        return False, f"Output file missing: {output_path}"
    try:
        text = output_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        return False, f"Unable to read output file: {exc}"
    if not text:
        return False, f"Output file is empty: {output_path}"

    if norm in REVIEW_ROLES:
        first_line = text.splitlines()[0].strip().upper()
        if re.match(r"^VERDICT:\s*(PASS|CHANGES)\b", first_line):
            return True, first_line
        return False, f"Line 1 of {output_path.name} must start with 'VERDICT: PASS' or 'VERDICT: CHANGES'"

    if norm == "spec_writer":
        if "## Acceptance criteria" in text or "## Goal" in text or text.startswith("#"):
            return True, "spec.md present"
        return False, "spec.md is missing expected markdown headings"

    if norm == "builder":
        if "## Changes" in text or "## Acceptance criteria" in text or text.startswith("#"):
            return True, "build.md present"
        return False, "build.md is missing expected markdown headings"

    return True, "ok"


def read_job_route_file(job_dir: Path) -> dict[str, Any]:
    route_path = job_dir / "route.json"
    if not route_path.exists():
        return {}
    try:
        data = json.loads(route_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def write_job_route_file(job_dir: Path, payload: dict[str, Any]) -> Path:
    route_path = job_dir / "route.json"
    atomic_write_text(route_path, json.dumps(payload, indent=2) + "\n")
    return route_path


def _store_for_root(root: Path) -> RepoBoardStore:
    slug = detect_project(root)["slug"]
    return RepoBoardStore(root, project_slug=slug)


def _sync_db_best_effort(root: Path) -> None:
    try:
        from factory_kit.workflow import sync_repo_to_db

        sync_repo_to_db(root)
    except Exception:
        pass


def plan_route(
    root: Path,
    job_id: str | None = None,
    *,
    profile: str | None = None,
    route_overrides: dict[str, str] | None = None,
    save: bool = False,
) -> dict[str, Any]:
    """Resolve effective role→runtime routing and run preflight checks."""
    resolved_root = root.expanduser().resolve()
    routing_cfg = load_routing_config(resolved_root)
    runtimes_cfg = get_runtimes_config()
    dispatch_cfg = get_dispatch_config()
    fallback_to_inline = bool(dispatch_cfg.get("fallback_to_inline", False))

    saved_route: dict[str, Any] = {}
    job_dir: Path | None = None
    if job_id:
        job_dir = resolved_root / "factory" / "jobs" / job_id
        saved_route = read_job_route_file(job_dir)

    effective_profile = (
        str(profile).strip()
        if profile is not None and str(profile).strip()
        else str(saved_route.get("profile") or routing_cfg["default_profile"] or "inline").strip()
    )
    profiles = routing_cfg["profiles"]
    if effective_profile not in profiles:
        available = ", ".join(sorted(profiles.keys()))
        raise ValueError(f"Unknown routing profile '{effective_profile}'. Available profiles: {available}")

    merged_overrides: dict[str, str] = {}
    if isinstance(saved_route.get("overrides"), dict):
        for rk, rv in saved_route["overrides"].items():
            try:
                merged_overrides[normalize_role(rk)] = str(rv).strip()
            except ValueError:
                continue
    if route_overrides:
        for rk, rv in route_overrides.items():
            merged_overrides[normalize_role(rk)] = str(rv).strip()

    profile_map = profiles.get(effective_profile, {})
    raw_role_map: dict[str, str] = {}
    for role in VALID_ROLES:
        target = merged_overrides.get(role) or profile_map.get(role) or "inline"
        raw_role_map[role] = target

    hc_backend = resolve_herdr_backend()
    hc_ready = bool(hc_backend and hc_backend[0] == "hc")

    errors: list[str] = []
    warnings: list[str] = []
    resolved_roles: dict[str, dict[str, Any]] = {}
    uses_herdr = False

    for role, target in raw_role_map.items():
        if target.lower() == "inline":
            resolved_roles[role] = {
                "mode": "inline",
                "runtime": "inline",
                "kind": "inline",
                "argv": [],
                "machine": "",
            }
            continue

        rt_def = runtimes_cfg.get(target)
        role_errors: list[str] = []
        role_warnings: list[str] = []

        if rt_def is None:
            role_errors.append(
                f"Role '{role}' references runtime '{target}', which is not defined under [runtimes.{target}] in ~/.factory-kit/config.toml"
            )
        else:
            argv = list(rt_def.get("argv") or [])
            kind = str(rt_def.get("kind") or "custom")
            machine = str(rt_def.get("machine") or "").strip()

            if not argv:
                role_errors.append(f"Runtime '{target}' has empty argv in ~/.factory-kit/config.toml")
            if not hc_ready:
                role_errors.append(
                    f"Role '{role}' requires herdr-core (`hc`) for runtime '{target}', but `hc` is unavailable or disabled"
                )
            if machine:
                try:
                    m_status = check_remote_machine(resolved_root, machine)
                    if not m_status["online"]:
                        role_errors.append(
                            m_status.get("error")
                            or f"Remote machine '{machine}' for runtime '{target}' is offline"
                        )
                except ValueError as exc:
                    role_errors.append(str(exc))
            elif argv:
                resolved_bin = _find_local_binary(argv[0])
                if not resolved_bin:
                    role_errors.append(f"Executable '{argv[0]}' for runtime '{target}' not found in PATH")
            if kind == "codex" and "--no-daemon" not in argv:
                role_warnings.append(
                    f"Runtime '{target}' (codex) omits '--no-daemon'; Factory Kit will append '--no-daemon' automatically so Codex stays inside hc"
                )

        if role_errors and fallback_to_inline:
            warnings.extend([f"{e} (falling back to inline)" for e in role_errors])
            resolved_roles[role] = {
                "mode": "inline",
                "runtime": "inline",
                "kind": "inline",
                "argv": [],
                "machine": "",
                "fallback_from": target,
            }
            continue

        errors.extend(role_errors)
        warnings.extend(role_warnings)

        if rt_def is not None:
            uses_herdr = True
            eff_argv = list(rt_def.get("argv") or [])
            if rt_def.get("kind") == "codex" and "--no-daemon" not in eff_argv:
                eff_argv.append("--no-daemon")
            resolved_roles[role] = {
                "mode": "herdr",
                "runtime": target,
                "kind": str(rt_def.get("kind") or "custom"),
                "argv": eff_argv,
                "machine": str(rt_def.get("machine") or ""),
                "timeout_s": rt_def.get("timeout_s"),
            }
        else:
            resolved_roles[role] = {
                "mode": "error",
                "runtime": target,
                "kind": "unknown",
                "argv": [],
                "machine": "",
            }

    compact_routes = {role: info["runtime"] for role, info in resolved_roles.items()}
    result: dict[str, Any] = {
        "job_id": job_id,
        "profile": effective_profile,
        "overrides": merged_overrides,
        "uses_herdr": uses_herdr,
        "hc_ready": hc_ready,
        "ready": len(errors) == 0,
        "roles": resolved_roles,
        "routes": compact_routes,
        "warnings": warnings,
        "errors": errors,
    }

    if save and job_id and job_dir is not None:
        job_dir.mkdir(parents=True, exist_ok=True)
        write_job_route_file(
            job_dir,
            {
                "profile": effective_profile,
                "overrides": merged_overrides,
                "routes": compact_routes,
                "updated_at": utc_now_iso(),
            },
        )
        store = _store_for_root(resolved_root)
        try:
            def _mut(job: dict[str, Any]) -> dict[str, Any]:
                rt = dict(job.get("runtime") or {}) if isinstance(job.get("runtime"), dict) else {}
                rt["profile"] = effective_profile
                rt["routes"] = compact_routes
                rt["updated_at"] = utc_now_iso()
                job["runtime"] = rt
                job["updated"] = utc_now_iso()
                return job

            store.update_job(job_id, _mut)
            store.emit_event(
                job_id,
                "route.updated",
                {"profile": effective_profile, "routes": compact_routes},
            )
            _sync_db_best_effort(resolved_root)
        except KeyError:
            pass

    return result


# ---------------------------------------------------------------------------
# Global dispatch worker slot queue (cross-repo fcntl.flock)
# ---------------------------------------------------------------------------


def get_dispatch_slots_dir() -> Path:
    return get_home_dir() / "dispatch-slots"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_slots_state_unlocked(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"active": [], "queued": []}
    try:
        raw = state_path.read_text(encoding="utf-8").strip()
        data = json.loads(raw) if raw else {}
    except (OSError, json.JSONDecodeError):
        return {"active": [], "queued": []}
    active = [e for e in (data.get("active") or []) if isinstance(e, dict) and _pid_alive(int(e.get("pid") or 0))]
    queued = [e for e in (data.get("queued") or []) if isinstance(e, dict) and _pid_alive(int(e.get("pid") or 0))]
    return {"active": active, "queued": queued}


def _mutate_slots_state(slots_dir: Path, fn: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    slots_dir.mkdir(parents=True, exist_ok=True)
    lock_path = slots_dir / "state.lock"
    state_path = slots_dir / "state.json"
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            cur = _read_slots_state_unlocked(state_path)
            nxt = fn(cur)
            tmp = state_path.with_name(f".state.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(nxt, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, state_path)
            return nxt
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def get_dispatch_queue_state() -> dict[str, Any]:
    try:
        cfg = get_dispatch_config()
    except Exception:
        cfg = {}
    max_workers = max(1, int(cfg.get("max_active_workers") or 2))
    state_path = get_dispatch_slots_dir() / "state.json"
    try:
        if not state_path.exists():
            return {"max_active_workers": max_workers, "active": [], "queued": []}
        data = _read_slots_state_unlocked(state_path)
        return {
            "max_active_workers": max_workers,
            "active": data["active"],
            "queued": data["queued"],
        }
    except OSError:
        return {"max_active_workers": max_workers, "active": [], "queued": []}


@contextmanager
def acquire_dispatch_slot(
    project_slug: str,
    job_id: str,
    role: str,
    runtime_id: str,
    *,
    max_active_workers: int | None = None,
    poll_ms: int | None = None,
) -> Iterator[int | None]:
    """Acquire one of N global Herdr dispatch worker slots using kernel fcntl.flock."""

    def _limits(prev_max: int = 2, prev_poll: float = 1.0) -> tuple[int, float]:
        if max_active_workers is not None and poll_ms is not None:
            return max(1, int(max_active_workers)), max(0.05, int(poll_ms) / 1000.0)
        try:
            cfg = get_dispatch_config()
        except Exception:
            return prev_max, prev_poll
        m = max(1, int(max_active_workers if max_active_workers is not None else (cfg.get("max_active_workers") or 2)))
        p = max(0.05, int(poll_ms if poll_ms is not None else (cfg.get("queue_poll_ms") or 1000)) / 1000.0)
        return m, p

    slots_count, poll_s = _limits()
    slots_dir = get_dispatch_slots_dir()
    token = secrets.token_hex(6)
    pid = os.getpid()
    queued_at = utc_now_iso()

    try:
        slots_dir.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        yield None
        return

    acquired_fh = None
    acquired_slot: int | None = None
    registered_queued = False
    last_log_ts = 0.0

    try:
        while True:
            slots_count, poll_s = _limits(slots_count, poll_s)
            for idx in range(slots_count):
                slot_path = slots_dir / f"slot-{idx}.lock"
                fh = slot_path.open("a+", encoding="utf-8")
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired_fh = fh
                    acquired_slot = idx
                    break
                except BlockingIOError:
                    fh.close()
                except PermissionError:
                    fh.close()
                    yield None
                    return

            if acquired_slot is not None:
                break

            if not registered_queued:
                registered_queued = True

                def _add_queued(st: dict[str, Any]) -> dict[str, Any]:
                    st["queued"] = [e for e in st["queued"] if e.get("token") != token]
                    st["queued"].append(
                        {
                            "token": token,
                            "project": project_slug,
                            "job_id": job_id,
                            "role": role,
                            "runtime": runtime_id,
                            "pid": pid,
                            "queued_at": queued_at,
                        }
                    )
                    return st

                _mutate_slots_state(slots_dir, _add_queued)

            now_m = time.monotonic()
            if now_m - last_log_ts >= 15.0:
                last_log_ts = now_m
                st = get_dispatch_queue_state()
                holders = ", ".join(f"{e.get('job_id')}:{e.get('role')}" for e in st["active"]) or "another worker"
                print(
                    f"[dispatch-queue] Waiting for worker slot (max={slots_count}, active: {holders})",
                    file=sys.stderr,
                    flush=True,
                )
            time.sleep(poll_s)

        started_at = utc_now_iso()

        def _mark_active(st: dict[str, Any]) -> dict[str, Any]:
            st["queued"] = [e for e in st["queued"] if e.get("token") != token]
            st["active"] = [e for e in st["active"] if e.get("token") != token]
            st["active"].append(
                {
                    "token": token,
                    "project": project_slug,
                    "job_id": job_id,
                    "role": role,
                    "runtime": runtime_id,
                    "pid": pid,
                    "slot": acquired_slot,
                    "queued_at": queued_at,
                    "started_at": started_at,
                }
            )
            return st

        _mutate_slots_state(slots_dir, _mark_active)
        yield acquired_slot
    finally:
        try:
            def _remove(st: dict[str, Any]) -> dict[str, Any]:
                st["queued"] = [e for e in st["queued"] if e.get("token") != token]
                st["active"] = [e for e in st["active"] if e.get("token") != token]
                return st

            _mutate_slots_state(slots_dir, _remove)
        except OSError:
            pass
        if acquired_fh is not None:
            try:
                fcntl.flock(acquired_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                acquired_fh.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Brief rendering & worker execution
# ---------------------------------------------------------------------------


def _strip_frontmatter(text: str) -> str:
    if not text.startswith("---"):
        return text.strip()
    parts = text.split("---", 2)
    if len(parts) == 3:
        return parts[2].strip()
    return text.strip()


def _load_role_instructions(root: Path, role: str) -> str:
    norm = normalize_role(role)
    template_name = ROLE_TEMPLATES[norm]
    local_candidate = root / ".claude" / "agents" / template_name
    if local_candidate.exists():
        return _strip_frontmatter(local_candidate.read_text(encoding="utf-8"))

    pkg_dir = Path(__file__).resolve().parent / "templates" / "agents" / template_name
    if pkg_dir.exists():
        return _strip_frontmatter(pkg_dir.read_text(encoding="utf-8"))

    res_path = resources.files("factory_kit").joinpath("templates", "agents", template_name)
    return _strip_frontmatter(res_path.read_text(encoding="utf-8"))


def render_dispatch_brief(
    *,
    root: Path,
    job_id: str,
    job: dict[str, Any],
    role: str,
    round_num: int,
    worktree: Path | None,
    target_output: Path,
    sentinel_path: Path,
    picked_reviewers: list[str] | None = None,
    extra_note: str | None = None,
    remote_paths: dict[str, str] | None = None,
) -> Path:
    """Write a self-contained brief file under JOB/dispatches/ for external CLI agents."""
    norm = normalize_role(role)
    job_dir = root / "factory" / "jobs" / job_id
    dispatches_dir = job_dir / "dispatches"
    dispatches_dir.mkdir(parents=True, exist_ok=True)
    brief_path = dispatches_dir / f"r{round_num}-{norm}.brief.md"

    role_body = _load_role_instructions(root, norm)
    branch = str(job.get("branch") or f"factory/{job_id}")
    if remote_paths:
        eff_root = remote_paths["root"]
        eff_job_dir = remote_paths["job_dir"]
        wt_str = remote_paths["worktree"]
        eff_config = posixpath.join(eff_root, "factory", "config.json")
        round_dir_str = posixpath.join(eff_job_dir, f"round-{max(1, round_num)}")
        eff_target_output = remote_paths["target_output"]
        eff_sentinel = remote_paths["sentinel_path"]
        feature_str = posixpath.join(eff_job_dir, "feature.md")
        spec_notes_str = posixpath.join(eff_job_dir, "spec-notes.md")
    else:
        eff_root = str(root)
        eff_job_dir = str(job_dir)
        wt_str = str(worktree.resolve()) if worktree else str((root / str(job.get("worktree") or f".worktrees/{job_id}")).resolve())
        eff_config = str(root / "factory" / "config.json")
        round_dir = job_dir / f"round-{max(1, round_num)}"
        if norm in REVIEW_ROLES:
            round_dir.mkdir(parents=True, exist_ok=True)
        round_dir_str = str(round_dir)
        eff_target_output = str(target_output)
        eff_sentinel = str(sentinel_path)
        feature_str = str(job_dir / "feature.md")
        spec_notes_str = str(job_dir / "spec-notes.md")

    context_lines = [
        f"# Factory Dispatch Brief — `{job_id}` (`{norm}`, round {round_num})",
        "",
        "## Job Context",
        f"- **ROOT**: `{eff_root}`",
        f"- **JOB**: `{eff_job_dir}`",
        f"- **TITLE**: {job.get('title') or job_id}",
        f"- **BRANCH**: `{branch}`",
        f"- **WORKTREE**: `{wt_str}`",
        f"- **CONFIG**: `{eff_config}`",
        f"- **ROUND**: `{round_num}`",
    ]
    if norm == "spec_writer":
        context_lines.append(f"- **FEATURE**: `{feature_str}`")
        if (job_dir / "spec-notes.md").exists():
            context_lines.append(f"- **REVISION NOTES**: `{spec_notes_str}`")
    if norm in REVIEW_ROLES:
        context_lines.append(f"- **ROUND_DIR**: `{round_dir_str}`")
        if picked_reviewers:
            context_lines.append(f"- **Picked reviewers**: {', '.join(picked_reviewers)}")
    if extra_note:
        context_lines.append(f"- **ORCHESTRATOR NOTE**: {extra_note}")

    completion_lines = [
        "",
        "## Strict Completion Contract",
        f"1. Write your complete deliverable to `{eff_target_output}` following the exact format required by the role instructions below.",
    ]
    if norm == "builder":
        completion_lines.append(
            f"2. Commit your work on branch `{branch}` inside `{wt_str}` (never push, never merge, never touch `ROOT`)."
        )
        completion_lines.append(
            f"3. After `{eff_target_output}` is written and committed, write a single line `DONE` to `{eff_sentinel}` to signal completion."
        )
    else:
        completion_lines.append(
            f"2. After `{eff_target_output}` is written and saved, write a single line `DONE` to `{eff_sentinel}` to signal completion."
        )
    completion_lines.extend(
        [
            "4. Do NOT launch subagents, do NOT mutate `factory/board.json`, and do NOT run `git push`.",
            "",
            "---",
            "",
            "## Role Instructions",
            "",
            role_body,
            "",
        ]
    )

    atomic_write_text(brief_path, "\n".join(context_lines + completion_lines))
    return brief_path


def _stage_remote_job_context(
    hc_machine: str,
    local_job_dir: Path,
    remote_job_dir: str,
) -> list[str]:
    """Copy relevant local job markdown artifacts to the remote staging job folder."""
    copied: list[str] = []
    if not local_job_dir.exists():
        return copied
    top_files = (
        "feature.md",
        "spec.md",
        "spec-notes.md",
        "build.md",
        "verify.md",
        "human-note.md",
        "decision.md",
    )
    for fname in top_files:
        p = local_job_dir / fname
        if p.exists() and p.is_file():
            write_remote_file(hc_machine, posixpath.join(remote_job_dir, fname), p.read_text(encoding="utf-8", errors="replace"))
            copied.append(fname)
    for rdir in sorted(local_job_dir.glob("round-*")):
        if not rdir.is_dir():
            continue
        for md in sorted(rdir.glob("*.md")):
            rel = f"{rdir.name}/{md.name}"
            write_remote_file(hc_machine, posixpath.join(remote_job_dir, rel), md.read_text(encoding="utf-8", errors="replace"))
            copied.append(rel)
    return copied


def _record_dispatch_history(
    root: Path,
    job_id: str,
    entry: dict[str, Any],
    *,
    event_name: str,
) -> None:
    store = _store_for_root(root)
    try:
        def _mut(job: dict[str, Any]) -> dict[str, Any]:
            rt = dict(job.get("runtime") or {}) if isinstance(job.get("runtime"), dict) else {}
            dispatches = list(rt.get("dispatches") or [])
            dispatches.append(entry)
            rt["dispatches"] = dispatches[-30:]
            rt["updated_at"] = utc_now_iso()
            job["runtime"] = rt
            job["updated"] = utc_now_iso()
            return job

        store.update_job(job_id, _mut)
        store.emit_event(job_id, event_name, entry, runtime=str(entry.get("runtime") or "herdr"))
        _sync_db_best_effort(root)
    except KeyError:
        pass


def _save_terminal_log(target: str, log_path: Path) -> str | None:
    try:
        res = read_agent_output(target, lines=250)
        text = str(res.get("text") or "")
        if text:
            atomic_write_text(log_path, text)
            return str(log_path)
    except HerdrError:
        pass
    return None


def dispatch_role(
    root: Path,
    job_id: str,
    *,
    role: str,
    round_num: int | None = None,
    worktree: Path | None = None,
    profile: str | None = None,
    route_overrides: dict[str, str] | None = None,
    picked_reviewers: list[str] | None = None,
    extra_note: str | None = None,
    timeout_s: int | None = None,
    keep_pane: bool | None = None,
    show_tab: bool | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Dispatch a single factory role to a Herdr (`hc`) worker terminal and wait for completion."""
    resolved_root = root.expanduser().resolve()
    norm_role = normalize_role(role)
    store = _store_for_root(resolved_root)
    job = store.get_job(job_id)

    plan = plan_route(
        resolved_root,
        job_id,
        profile=profile,
        route_overrides=route_overrides,
        save=False,
    )
    role_plan = plan["roles"][norm_role]
    if role_plan["mode"] == "inline":
        return {
            "ok": True,
            "mode": "inline",
            "job_id": job_id,
            "role": norm_role,
            "runtime": "inline",
            "profile": plan["profile"],
            "message": f"Role '{norm_role}' is routed to inline; run with native subagent.",
        }

    if not plan["ready"]:
        raise RuntimeError("Routing preflight failed: " + "; ".join(plan["errors"]))

    eff_round = int(round_num if round_num is not None else (job.get("round") or (0 if norm_role == "spec_writer" else 1)))
    if norm_role != "spec_writer" and eff_round < 1:
        eff_round = 1

    wt_path = worktree.expanduser().resolve() if worktree else (resolved_root / str(job.get("worktree") or f".worktrees/{job_id}")).resolve()
    cwd = resolved_root if norm_role == "spec_writer" else wt_path
    if norm_role != "spec_writer" and not cwd.exists():
        raise FileNotFoundError(f"Worktree does not exist for role '{norm_role}': {cwd}")

    job_dir = resolved_root / "factory" / "jobs" / job_id
    target_output = target_output_path(job_dir, norm_role, eff_round)
    dispatches_dir = job_dir / "dispatches"
    dispatches_dir.mkdir(parents=True, exist_ok=True)
    sentinel_path = dispatches_dir / f"r{eff_round}-{norm_role}.done"
    log_path = dispatches_dir / f"r{eff_round}-{norm_role}.log"

    dispatch_cfg = get_dispatch_config()
    eff_timeout = int(
        timeout_s
        or role_plan.get("timeout_s")
        or dispatch_cfg.get("default_timeout_s")
        or 1200
    )
    startup_timeout = max(10, int(dispatch_cfg.get("startup_timeout_s") or 60))
    close_pane = (
        (not keep_pane)
        if keep_pane is not None
        else bool(dispatch_cfg.get("close_pane_on_done", True))
    )
    eff_show_tab = bool(show_tab if show_tab is not None else dispatch_cfg.get("show_tab", False))

    runtime_id = str(role_plan["runtime"])
    argv = list(role_plan["argv"])
    machine = str(role_plan.get("machine") or "") or None
    slug_safe = job_terminal_name("fk", job_id, f"{norm_role}-r{eff_round}")

    remote_machine_info: dict[str, Any] | None = None
    hc_machine: str | None = None
    remote_stage: str | None = None
    remote_job_dir: str | None = None
    remote_brief_path: str | None = None
    remote_target_output: str | None = None
    remote_sentinel_path: str | None = None
    remote_wt: str | None = None
    remote_paths_map: dict[str, str] | None = None

    if machine:
        remote_machine_info = resolve_remote_machine(resolved_root, machine)
        hc_machine = remote_machine_info["hc_machine"]
        tok = secrets.token_hex(5)
        remote_stage = f"/tmp/fk-dispatch-{store.project_name}-{job_id}-r{eff_round}-{norm_role}-{tok}"
        remote_job_dir = posixpath.join(remote_stage, "job")
        rel_out = target_output.relative_to(job_dir).as_posix()
        remote_target_output = posixpath.join(remote_job_dir, rel_out)
        remote_sentinel_path = posixpath.join(remote_stage, f"r{eff_round}-{norm_role}.done")
        remote_brief_path = posixpath.join(remote_stage, f"r{eff_round}-{norm_role}.brief.md")
        wt_rel = f".worktrees/fk-dispatch-{job_id}" if norm_role == "builder" else remote_machine_info["warm_worktree"]
        remote_wt = (
            wt_rel
            if wt_rel.startswith("/")
            else posixpath.normpath(posixpath.join(remote_machine_info["root_path"], wt_rel))
        )
        remote_paths_map = {
            "root": remote_machine_info["root_path"],
            "job_dir": remote_job_dir,
            "worktree": remote_wt,
            "target_output": remote_target_output,
            "sentinel_path": remote_sentinel_path,
        }

    brief_path = render_dispatch_brief(
        root=resolved_root,
        job_id=job_id,
        job=job,
        role=norm_role,
        round_num=eff_round,
        worktree=wt_path if norm_role != "spec_writer" else None,
        target_output=target_output,
        sentinel_path=sentinel_path,
        picked_reviewers=picked_reviewers,
        extra_note=extra_note,
        remote_paths=remote_paths_map,
    )

    trigger_brief = remote_brief_path or str(brief_path)
    trigger_out = remote_target_output or str(target_output)
    trigger_sentinel = remote_sentinel_path or str(sentinel_path)
    trigger_prompt = (
        f"Read and execute {trigger_brief}. "
        f"Write the deliverable to {trigger_out} and write DONE to {trigger_sentinel} when finished."
    )

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "mode": "herdr",
            "job_id": job_id,
            "role": norm_role,
            "round": eff_round,
            "profile": plan["profile"],
            "runtime": runtime_id,
            "kind": role_plan["kind"],
            "machine": machine,
            "argv": argv,
            "cwd": str(remote_wt if machine else cwd),
            "terminal_name": slug_safe,
            "brief_path": str(brief_path),
            "remote_brief_path": remote_brief_path,
            "target_output": str(target_output),
            "sentinel_path": str(sentinel_path),
            "trigger_prompt": trigger_prompt,
            "close_pane_on_done": close_pane,
            "timeout_s": eff_timeout,
        }

    # Snapshot prior output + HEAD before launching worker
    prev_output_sha = _file_sha256(target_output)
    prev_head_sha = _git_head_sha(wt_path) if norm_role == "builder" else None
    if sentinel_path.exists():
        try:
            sentinel_path.unlink()
        except OSError:
            pass

    started_at = utc_now_iso()
    started_mono = time.monotonic()
    terminal_addr: str | None = None
    final_status = "failed"
    final_error: str | None = None
    blocked_notified = False
    slot_used: int | None = None
    commits_pulled: int | None = None

    with acquire_dispatch_slot(store.project_name, job_id, norm_role, runtime_id) as slot:
        slot_used = slot
        try:
            spawn_cwd: Path | str = cwd
            if machine and remote_machine_info and hc_machine and remote_stage and remote_job_dir and remote_brief_path:
                policy = load_repo_policy(resolved_root)
                base_ref = policy["base_branch"]
                sync_src = resolved_root if norm_role == "spec_writer" else wt_path
                wt_rel = (
                    f".worktrees/fk-dispatch-{job_id}"
                    if norm_role == "builder"
                    else remote_machine_info["warm_worktree"]
                )
                branch_for_sync = str(job.get("branch") or f"factory/{job_id}") if norm_role == "builder" else None
                sync_res = sync_worktree_to_remote(
                    remote_machine_info,
                    sync_src,
                    base_ref,
                    worktree_rel=wt_rel,
                    branch_name=branch_for_sync,
                )
                remote_wt = sync_res["remote_worktree"]
                spawn_cwd = remote_wt
                _stage_remote_job_context(hc_machine, job_dir, remote_job_dir)
                write_remote_file(hc_machine, remote_brief_path, brief_path.read_text(encoding="utf-8"))

            labels = {
                "factory_project": store.project_name,
                "factory_job": job_id,
                "factory_role": norm_role,
                "factory_runtime": runtime_id,
                "factory_round": f"R{eff_round}",
            }
            if machine:
                labels["factory_machine"] = machine
            spawned = spawn_worker_terminal(
                name=slug_safe,
                cwd=spawn_cwd,
                argv=argv,
                machine=hc_machine,
                labels=labels,
                show_tab=eff_show_tab,
            )
            terminal_addr = str(spawned["address"])

            # Wait for interactive CLI to finish booting before sending the brief trigger
            ready_deadline = time.monotonic() + startup_timeout
            wait_terminal(terminal_addr, timeout=min(15.0, float(startup_timeout)))
            while time.monotonic() < ready_deadline:
                try:
                    info = get_terminal(terminal_addr, timeout=4.0)
                except HerdrError:
                    time.sleep(1.0)
                    continue
                st = info.get("status") or ""
                if info.get("state") == "finished":
                    raise RuntimeError(f"Worker terminal '{terminal_addr}' exited immediately during startup")
                if st in ("idle", "done", ""):
                    break
                if st == "blocked" and not blocked_notified:
                    blocked_notified = True
                    notify(
                        f"Factory worker blocked ({store.project_name})",
                        f"{job_id} · {norm_role} ({runtime_id}) needs approval in Herdr ({terminal_addr})",
                        sound="request",
                    )
                wait_terminal(terminal_addr, timeout=min(15.0, max(5.0, ready_deadline - time.monotonic())))

            send_terminal_text(terminal_addr, trigger_prompt)

            deadline = time.monotonic() + eff_timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    final_status = "timeout"
                    final_error = f"Worker '{runtime_id}' timed out after {eff_timeout}s without completing {target_output.name}"
                    break

                wait_chunk = min(45.0, max(5.0, remaining))
                wait_res = wait_terminal(terminal_addr, timeout=wait_chunk)

                try:
                    info = get_terminal(terminal_addr, timeout=4.0)
                    t_state = str(info.get("state") or wait_res.get("state") or "live").lower()
                    t_status = str(info.get("status") or wait_res.get("status") or "").lower()
                except HerdrError:
                    t_state = str(wait_res.get("state") or "live").lower()
                    t_status = str(wait_res.get("status") or "").lower()

                if machine and hc_machine and remote_sentinel_path and remote_target_output:
                    sentinel_done = remote_path_exists(hc_machine, remote_sentinel_path, timeout=10.0)
                    should_pull = sentinel_done or t_status in ("idle", "done") or t_state == "finished"
                    output_valid = False
                    valid_detail = f"Waiting for remote {target_output.name}"
                    if should_pull and remote_path_exists(hc_machine, remote_target_output, timeout=10.0):
                        try:
                            remote_content = read_remote_file(hc_machine, remote_target_output, timeout=30.0)
                            target_output.parent.mkdir(parents=True, exist_ok=True)
                            atomic_write_text(target_output, remote_content)
                            output_valid, valid_detail = validate_role_output(norm_role, target_output)
                        except HerdrError as exc:
                            valid_detail = str(exc)

                    cur_sha = _file_sha256(target_output)
                    output_updated = bool(
                        output_valid and cur_sha is not None and (prev_output_sha is None or cur_sha != prev_output_sha)
                    )
                    if (sentinel_done and output_valid) or (
                        output_updated and (t_status in ("idle", "done") or t_state == "finished")
                    ):
                        if norm_role == "builder" and remote_machine_info and remote_wt and prev_head_sha:
                            pull_res = pull_builder_commits_from_remote(
                                remote_machine_info,
                                remote_wt,
                                wt_path,
                                prev_head_sha,
                            )
                            commits_pulled = int(pull_res["commits_pulled"])
                            if commits_pulled > 0 or sentinel_done:
                                final_status = "completed"
                                break
                        else:
                            final_status = "completed"
                            break
                else:
                    sentinel_done = sentinel_path.exists()
                    cur_sha = _file_sha256(target_output)
                    output_valid, valid_detail = validate_role_output(norm_role, target_output)
                    output_updated = bool(
                        output_valid and cur_sha is not None and (prev_output_sha is None or cur_sha != prev_output_sha)
                    )

                    if sentinel_done and output_valid:
                        final_status = "completed"
                        break

                    if output_updated and (t_status in ("idle", "done") or t_state == "finished"):
                        if norm_role == "builder":
                            new_head = _git_head_sha(wt_path)
                            if prev_head_sha is None or new_head != prev_head_sha:
                                final_status = "completed"
                                break
                        else:
                            final_status = "completed"
                            break

                if t_status == "blocked":
                    if not blocked_notified:
                        blocked_notified = True
                        notify(
                            f"Factory worker blocked ({store.project_name})",
                            f"{job_id} · {norm_role} ({runtime_id}) waiting for input in Herdr ({terminal_addr})",
                            sound="request",
                        )
                        store.emit_event(
                            job_id,
                            "dispatch.blocked",
                            {
                                "role": norm_role,
                                "round": eff_round,
                                "runtime": runtime_id,
                                "machine": machine,
                                "pane_id": terminal_addr,
                            },
                            runtime=runtime_id,
                        )
                    time.sleep(min(5.0, max(1.0, deadline - time.monotonic())))
                    continue
                else:
                    blocked_notified = False

                if t_status == "error":
                    final_status = "error"
                    final_error = f"Worker '{runtime_id}' reported status=error in Herdr ({terminal_addr})"
                    break

                if t_state == "finished":
                    final_status = "failed"
                    final_error = (
                        f"Worker '{runtime_id}' exited before satisfying output contract ({valid_detail})"
                    )
                    break

        except Exception as exc:
            final_status = "failed"
            final_error = str(exc)
        finally:
            saved_log: str | None = None
            if terminal_addr:
                if final_status != "completed":
                    saved_log = _save_terminal_log(terminal_addr, log_path)
                if close_pane:
                    kill_terminal(terminal_addr, remove=True, best_effort=True)
            if machine and hc_machine and remote_stage:
                exec_remote(hc_machine, ["rm", "-rf", remote_stage], timeout=15.0)

    duration_s = max(0, int(round(time.monotonic() - started_mono)))
    finished_at = utc_now_iso()

    # Best-effort local token usage collection for Claude / Codex / Pi workers
    usage_summary: dict[str, Any] | None = None
    if not machine and role_plan["kind"] in ("claude", "codex", "pi"):
        try:
            from factory_kit.token_usage.store import collect_for_dispatch

            usage_payload = collect_for_dispatch(
                resolved_root,
                job_id,
                runtime_kind=str(role_plan["kind"]),
                role=norm_role,
                round_num=eff_round,
                cwd=cwd,
                started_at=started_at,
                finished_at=finished_at,
            )
            if usage_payload.get("summary", {}).get("total_tokens", 0) > 0:
                usage_summary = {
                    "total_tokens": usage_payload["summary"]["total_tokens"],
                    "estimated_cost_usd": usage_payload["summary"]["estimated_cost_usd"],
                    "models": usage_payload["summary"]["models"],
                }
        except Exception:
            pass

    entry: dict[str, Any] = {
        "role": norm_role,
        "round": eff_round,
        "runtime": runtime_id,
        "kind": role_plan["kind"],
        "machine": machine,
        "profile": plan["profile"],
        "status": final_status,
        "pane_id": terminal_addr,
        "pane_closed": bool(close_pane and terminal_addr),
        "slot": slot_used,
        "duration_s": duration_s,
        "started_at": started_at,
        "finished_at": finished_at,
        "output_path": str(target_output),
    }
    if usage_summary is not None:
        entry["usage"] = usage_summary
    if commits_pulled is not None:
        entry["commits_pulled"] = commits_pulled
    if final_error:
        entry["error"] = final_error

    _record_dispatch_history(
        resolved_root,
        job_id,
        entry,
        event_name="dispatch.completed" if final_status == "completed" else "dispatch.failed",
    )

    result: dict[str, Any] = {
        "ok": final_status == "completed",
        "mode": "herdr",
        "job_id": job_id,
        "role": norm_role,
        "round": eff_round,
        "profile": plan["profile"],
        "runtime": runtime_id,
        "kind": role_plan["kind"],
        "machine": machine,
        "status": final_status,
        "pane_id": terminal_addr,
        "pane_closed": bool(close_pane and terminal_addr),
        "duration_s": duration_s,
        "brief_path": str(brief_path),
        "output_path": str(target_output),
        "sentinel_path": str(sentinel_path),
    }
    if usage_summary is not None:
        result["usage"] = usage_summary
    if commits_pulled is not None:
        result["commits_pulled"] = commits_pulled
    if final_status == "completed" and norm_role in REVIEW_ROLES:
        first_line = target_output.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        result["verdict_line"] = first_line
    if norm_role == "builder":
        result["head_sha"] = _git_head_sha(wt_path)
    if final_error:
        result["error"] = final_error
    if saved_log:
        result["log_path"] = saved_log
    return result
