"""Role normalization, routing resolution, preflight checks, and output validation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from factory_kit.adapters.herdr import resolve_herdr_backend
from factory_kit.config import (
    detect_project,
    get_dispatch_config,
    get_runtimes_config,
    load_routing_config,
    utc_now_iso,
)
from factory_kit.ingest import RepoBoardStore, atomic_write_text
from factory_kit.remote import check_remote_machine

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
    """Resolve effective role->runtime routing and run preflight checks."""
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
            if (
                kind == "agy"
                and "--mode" not in argv
                and not any(a.startswith("--mode=") for a in argv)
                and "--dangerously-skip-permissions" not in argv
            ):
                role_warnings.append(
                    f"Runtime '{target}' (agy) omits '--mode'; Factory Kit will append '--mode auto' for non-interactive print-mode dispatch"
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
            if (
                rt_def.get("kind") == "agy"
                and "--mode" not in eff_argv
                and not any(a.startswith("--mode=") for a in eff_argv)
                and "--dangerously-skip-permissions" not in eff_argv
            ):
                eff_argv.extend(["--mode", "auto"])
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
