"""Per-repository detection and `factory/config.json` loaders (policy, routing, remote, tracker)."""

from __future__ import annotations

import copy
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from factory_kit.config.presets import DEFAULT_TRACKER_CONFIG, STACK_PRESETS, deep_merge


def _run_git(root: Path, args: list[str]) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _append_unique(target: list[str], additions: list[str]) -> list[str]:
    seen = set(target)
    out = list(target)
    for item in additions:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def detect_project(root: Path) -> dict[str, Any]:
    root = root.resolve()
    slns = sorted(p.relative_to(root).as_posix() for p in root.glob("*.slnx")) + sorted(
        p.relative_to(root).as_posix() for p in root.glob("*.sln")
    )
    csprojs = sorted(p.relative_to(root).as_posix() for p in root.glob("tests/**/*.csproj"))
    if not csprojs:
        csprojs = sorted(p.relative_to(root).as_posix() for p in root.glob("*/*Tests*.csproj"))

    excluded_tokens = ("integration", "devseed", "testsupport", "testhost")
    unit_test_projects = [
        p
        for p in csprojs
        if "fixtures" not in [part.lower() for part in Path(p).parts]
        and not any(tok in Path(p).stem.lower() for tok in excluded_tokens)
    ] or csprojs

    has_py_fe = (root / "backend" / "pyproject.toml").exists() and (root / "frontend" / "package.json").exists()
    has_root_pyproject = (root / "pyproject.toml").exists()
    has_fe = (root / "frontend" / "package.json").exists()

    if slns or list(root.glob("src/**/*.csproj")) or list(root.glob("*.csproj")):
        stack = "dotnet"
    elif has_py_fe or (has_root_pyproject and has_fe):
        stack = "python-ts"
    else:
        stack = "generic"

    remote_url = _run_git(root, ["remote", "get-url", "origin"]) or ""
    if "github.com" in remote_url:
        forge = "github"
    elif "dev.azure.com" in remote_url or "visualstudio.com" in remote_url:
        forge = "azure"
    else:
        forge = "manual"

    base_branch = "origin/main"
    if _run_git(root, ["rev-parse", "--verify", "origin/dev"]) or _run_git(root, ["rev-parse", "--verify", "dev"]):
        base_branch = "origin/dev"
    elif _run_git(root, ["rev-parse", "--verify", "origin/main"]) or _run_git(root, ["rev-parse", "--verify", "main"]):
        base_branch = "origin/main"

    slug = re.sub(r"[^a-z0-9-]+", "-", root.name.lower()).strip("-") or "project"
    name = root.name

    return {
        "slug": slug,
        "name": name,
        "root_path": str(root),
        "stack": stack,
        "forge": forge,
        "base_branch": base_branch,
        "remote_url": remote_url,
        "solution": slns[0] if slns else None,
        "test_project": unit_test_projects[0] if unit_test_projects else (csprojs[0] if csprojs else None),
        "test_projects": unit_test_projects,
        "has_frontend": has_fe,
        "docs": {
            "agents_md": (root / "AGENTS.md").exists(),
            "architecture_md": (root / "docs" / "ARCHITECTURE.md").exists(),
            "adr_dir": (root / "docs" / "adr").exists(),
            "codegraph": (root / ".codegraph").exists(),
        },
        "has_factory_dir": (root / "factory").exists(),
    }


def build_repo_config_dict(detected: dict[str, Any]) -> dict[str, Any]:
    stack = detected["stack"]
    preset = copy.deepcopy(STACK_PRESETS.get(stack, STACK_PRESETS["generic"]))
    cfg: dict[str, Any] = {
        "project": {
            "slug": detected["slug"],
            "name": detected["name"],
            "stack": stack,
            "forge": detected["forge"],
        },
        "policy": {
            "base_branch": detected["base_branch"],
            "e2e_enabled": preset["e2e_enabled"],
            "ui_globs": preset["ui_globs"],
            "escalate_globs": preset["escalate_globs"],
            "security_review_globs": preset["escalate_globs"] + preset["security_review_extra_globs"],
            "migration_or_model_globs": preset["migration_or_model_globs"],
            "test_ignore_globs": preset["test_ignore_globs"],
            "adr_dir": preset["adr_dir"],
            "adr_readme": preset["adr_readme"],
            "adr_template": preset["adr_template"],
        },
        "verify": copy.deepcopy(preset["verify"]),
    }
    if stack == "dotnet":
        cfg["verify"]["solution"] = detected.get("solution") or f"{detected['name']}.sln"
        test_projects = list(detected.get("test_projects") or [])
        if len(test_projects) > 1:
            cfg["verify"]["test_projects"] = test_projects
            cfg["verify"]["test_project"] = test_projects[0]
        else:
            cfg["verify"]["test_project"] = detected.get("test_project") or "tests/"
        if detected.get("has_frontend"):
            cfg["policy"]["ui_globs"] = _append_unique(
                cfg["policy"]["ui_globs"],
                ["frontend/**/*.tsx", "frontend/**/*.css", "frontend/src/**/i18n/**", "frontend/index.html"],
            )
            cfg["policy"]["test_ignore_globs"] = _append_unique(
                cfg["policy"]["test_ignore_globs"],
                ["frontend/tests/**", "**/*.test.ts", "**/*.test.tsx"],
            )
            cfg["verify"]["frontend_dir"] = "frontend"
            cfg["verify"]["frontend_commands"] = ["npm --prefix frontend test"]
    elif stack == "python-ts":
        cfg["ports"] = {"backend": 8100, "frontend": 5180}
        cfg["evidence"] = {"storageState": {"admin": ""}, "defaultRole": "admin"}
    return cfg


def load_repo_config(root: Path) -> dict[str, Any]:
    cfg_path = root / "factory" / "config.json"
    if not cfg_path.exists():
        return {}
    with cfg_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def resolve_project_slug(root: Path) -> str:
    """Return configured `project.slug` from factory/config.json, falling back to directory detection."""
    repo_cfg = load_repo_config(root)
    proj = repo_cfg.get("project")
    if isinstance(proj, dict):
        slug = str(proj.get("slug") or "").strip()
        if slug:
            return slug
    return detect_project(root)["slug"]


def load_repo_policy(root: Path, stack_hint: str | None = None) -> dict[str, Any]:
    repo_cfg = load_repo_config(root)
    stack = stack_hint or repo_cfg.get("project", {}).get("stack")
    if not stack:
        stack = detect_project(root)["stack"]
    preset = copy.deepcopy(STACK_PRESETS.get(stack, STACK_PRESETS["generic"]))
    policy = {
        "base_branch": preset["base_branch"],
        "e2e_enabled": preset["e2e_enabled"],
        "ui_globs": list(preset["ui_globs"]),
        "escalate_globs": list(preset["escalate_globs"]),
        "security_review_globs": list(preset["escalate_globs"]) + list(preset["security_review_extra_globs"]),
        "migration_or_model_globs": list(preset["migration_or_model_globs"]),
        "test_ignore_globs": list(preset["test_ignore_globs"]),
        "adr_dir": preset["adr_dir"],
        "adr_readme": preset["adr_readme"],
        "adr_template": preset["adr_template"],
    }
    custom_policy = repo_cfg.get("policy")
    if isinstance(custom_policy, dict):
        policy = deep_merge(policy, custom_policy)
    verify_cfg = copy.deepcopy(preset["verify"])
    if isinstance(repo_cfg.get("verify"), dict):
        verify_cfg = deep_merge(verify_cfg, repo_cfg["verify"])
    policy["verify"] = verify_cfg
    policy["forge"] = repo_cfg.get("project", {}).get("forge") or detect_project(root)["forge"]
    policy["stack"] = stack
    return policy


def load_routing_config(root: Path) -> dict[str, Any]:
    """Load per-project multi-runtime routing config from factory/config.json."""
    repo_cfg = load_repo_config(root)
    raw = repo_cfg.get("routing")
    default_profile = "inline"
    profiles: dict[str, dict[str, str]] = {"inline": {}}
    remote_roots: dict[str, str] = {}
    if isinstance(raw, dict):
        dp = str(raw.get("default_profile") or "inline").strip()
        if dp:
            default_profile = dp
        raw_profiles = raw.get("profiles")
        if isinstance(raw_profiles, dict):
            for pname, mapping in raw_profiles.items():
                clean_name = str(pname).strip()
                if not clean_name or not isinstance(mapping, dict):
                    continue
                profiles[clean_name] = {
                    str(role).strip().lower(): str(rt).strip()
                    for role, rt in mapping.items()
                    if str(role).strip() and str(rt).strip()
                }
        raw_remote = raw.get("remote_roots")
        if isinstance(raw_remote, dict):
            remote_roots = {
                str(m).strip(): str(p).strip()
                for m, p in raw_remote.items()
                if str(m).strip() and str(p).strip()
            }
    return {
        "default_profile": default_profile,
        "profiles": profiles,
        "remote_roots": remote_roots,
    }


def load_remote_config(root: Path) -> dict[str, Any]:
    """Load per-project remote execution settings from factory/config.json."""
    repo_cfg = load_repo_config(root)
    raw = repo_cfg.get("remote")
    routing = load_routing_config(root)

    verify_machine = ""
    fallback_to_local = False
    machines: dict[str, dict[str, str]] = {}

    for m_id, r_path in (routing.get("remote_roots") or {}).items():
        machines[m_id] = {
            "root_path": r_path,
            "warm_worktree": ".worktrees/_verify-runner",
            "factory_kit_bin": "",
        }

    if isinstance(raw, dict):
        verify_machine = str(raw.get("verify_machine") or "").strip()
        fallback_to_local = bool(raw.get("fallback_to_local", False))
        raw_machines = raw.get("machines")
        if isinstance(raw_machines, dict):
            for m_id, entry in raw_machines.items():
                clean_id = str(m_id).strip()
                if not clean_id:
                    continue
                if isinstance(entry, str) and entry.strip():
                    machines[clean_id] = {
                        "root_path": entry.strip(),
                        "warm_worktree": ".worktrees/_verify-runner",
                        "factory_kit_bin": "",
                    }
                elif isinstance(entry, dict):
                    rp = str(entry.get("root_path") or "").strip()
                    wt = str(entry.get("warm_worktree") or ".worktrees/_verify-runner").strip() or ".worktrees/_verify-runner"
                    fk_bin = str(entry.get("factory_kit_bin") or "").strip()
                    if rp:
                        machines[clean_id] = {
                            "root_path": rp,
                            "warm_worktree": wt,
                            "factory_kit_bin": fk_bin,
                        }

    return {
        "verify_machine": verify_machine,
        "fallback_to_local": fallback_to_local,
        "machines": machines,
    }


def load_tracker_config(root: Path) -> dict[str, Any]:
    repo_cfg = load_repo_config(root)
    merged = copy.deepcopy(DEFAULT_TRACKER_CONFIG)
    custom = repo_cfg.get("tracker")
    if isinstance(custom, dict):
        merged = deep_merge(merged, custom)
    provider = str(merged.get("provider") or "none").strip().lower()
    merged["provider"] = provider or "none"
    if not isinstance(merged.get("sync_on"), list):
        merged["sync_on"] = list(DEFAULT_TRACKER_CONFIG["sync_on"])
    if not isinstance(merged.get("tags"), list):
        merged["tags"] = []
    if not isinstance(merged.get("stage_map"), dict):
        merged["stage_map"] = {}
    if not isinstance(merged.get("adr_stage_map"), dict):
        merged["adr_stage_map"] = {}
    return merged
