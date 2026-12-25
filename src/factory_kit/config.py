"""Configuration, stack presets, repo auto-detection, and ~/.factory-kit/config.toml."""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today_str() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")


def get_home_dir() -> Path:
    env_home = os.environ.get("FACTORY_KIT_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".factory-kit").resolve()


def get_config_path() -> Path:
    return get_home_dir() / "config.toml"


def get_credentials_path() -> Path:
    return get_home_dir() / "credentials.toml"


def _toml_quote(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(item) for item in val) + "]"
    return _toml_quote(str(val))


DEFAULT_SERVER_CONFIG: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 8787,
}

DEFAULT_HERDR_CONFIG: dict[str, Any] = {
    "enabled": True,
    "binary": "auto",
    "session": "",
    "notify_stages": ["needs-human", "pr-open", "failed"],
    "notify_verify_fail": True,
    "notify_position": "bottom-right",
    "metadata_ttl_ms": 0,
}

DEFAULT_VERIFY_QUEUE_CONFIG: dict[str, Any] = {
    "max_concurrent": 1,
    "queue_poll_ms": 1000,
}

DEFAULT_DISPATCH_CONFIG: dict[str, Any] = {
    "max_active_workers": 2,
    "queue_poll_ms": 1000,
    "default_timeout_s": 1200,
    "startup_timeout_s": 60,
    "close_pane_on_done": True,
    "show_tab": False,
    "fallback_to_inline": False,
}

KNOWN_RUNTIME_KINDS: frozenset[str] = frozenset({"claude", "codex", "agy", "pi", "gemini", "custom"})

DEFAULT_TRACKER_CONFIG: dict[str, Any] = {
    "provider": "none",
    "enabled": False,
    "workspace_id": "",
    "list_id": "",
    "board_id": "",
    "group_id": "",
    "status_column_id": "",
    "subitem_status_column_id": "",
    "token_env": "",
    "token_file": "",
    "sync_mode": "auto",
    "sync_on": ["spec-review", "pr-open", "merged"],
    "collapse_single_slice": True,
    "sync_spec": True,
    "sync_adr": True,
    "tags": ["factory-kit"],
    "stage_map": {},
    "adr_stage_map": {},
    "api_base_url": "",
}


def load_global_config() -> dict[str, Any]:
    cfg_path = get_config_path()
    if not cfg_path.exists():
        return {"projects": []}
    with cfg_path.open("rb") as fh:
        data = tomllib.load(fh)
    if "projects" not in data or not isinstance(data["projects"], list):
        data["projects"] = []
    return data


def get_server_config() -> dict[str, Any]:
    cfg = load_global_config()
    raw = cfg.get("server")
    merged = copy.deepcopy(DEFAULT_SERVER_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def get_herdr_config() -> dict[str, Any]:
    cfg = load_global_config()
    raw = cfg.get("herdr")
    merged = copy.deepcopy(DEFAULT_HERDR_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def get_verify_queue_config() -> dict[str, Any]:
    cfg = load_global_config()
    raw = cfg.get("verify")
    merged = copy.deepcopy(DEFAULT_VERIFY_QUEUE_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def get_dispatch_config() -> dict[str, Any]:
    cfg = load_global_config()
    raw = cfg.get("dispatch")
    merged = copy.deepcopy(DEFAULT_DISPATCH_CONFIG)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def _infer_runtime_kind(argv: list[str]) -> str:
    if not argv:
        return "custom"
    exe = Path(argv[0]).name.lower()
    if exe in ("claude", "hdclaude"):
        return "claude"
    if exe == "codex":
        return "codex"
    if exe in ("agy", "antigravity"):
        return "agy"
    if exe in ("pi", "hd-agent"):
        return "pi"
    if exe == "gemini":
        return "gemini"
    return "custom"


def get_runtimes_config() -> dict[str, dict[str, Any]]:
    """Return normalized [runtimes.<id>] definitions from ~/.factory-kit/config.toml."""
    cfg = load_global_config()
    raw = cfg.get("runtimes")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for rt_id, entry in raw.items():
        key = str(rt_id).strip()
        if not key or not isinstance(entry, dict):
            continue
        raw_argv = entry.get("argv")
        if isinstance(raw_argv, str):
            argv = shlex.split(raw_argv)
        elif isinstance(raw_argv, list):
            argv = [str(a) for a in raw_argv if str(a).strip()]
        else:
            argv = []
        kind = str(entry.get("kind") or "").strip().lower() or _infer_runtime_kind(argv)
        machine = str(entry.get("machine") or "").strip()
        timeout_raw = entry.get("timeout_s")
        timeout_s = int(timeout_raw) if isinstance(timeout_raw, (int, float)) and int(timeout_raw) > 0 else None
        raw_env = entry.get("env")
        env_map = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
        out[key] = {
            "id": key,
            "argv": argv,
            "kind": kind if kind in KNOWN_RUNTIME_KINDS else "custom",
            "machine": machine,
            "timeout_s": timeout_s,
            "env": env_map,
        }
    return out


def get_machines_config() -> dict[str, dict[str, Any]]:
    """Return normalized [machines.<id>] remote worker definitions from ~/.factory-kit/config.toml."""
    cfg = load_global_config()
    raw = cfg.get("machines")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for m_id, entry in raw.items():
        key = str(m_id).strip()
        if not key or not isinstance(entry, dict):
            continue
        hc_machine = str(entry.get("hc_machine") or key).strip()
        v_max = max(1, int(entry.get("verify_max_concurrent") or 2))
        d_max = max(1, int(entry.get("dispatch_max_workers") or 2))
        pw = str(entry.get("pytest_workers")).strip() if entry.get("pytest_workers") is not None else None
        vw = str(entry.get("vitest_workers")).strip() if entry.get("vitest_workers") is not None else None
        fk_bin = str(entry.get("factory_kit_bin") or "factory-kit").strip() or "factory-kit"
        out[key] = {
            "id": key,
            "hc_machine": hc_machine,
            "verify_max_concurrent": v_max,
            "dispatch_max_workers": d_max,
            "pytest_workers": pw or None,
            "vitest_workers": vw or None,
            "fallback_to_local": bool(entry.get("fallback_to_local", False)),
            "factory_kit_bin": fk_bin,
        }
    return out


def get_pricing_overrides() -> dict[str, dict[str, float]]:
    """Return optional `[pricing."<model>"]` USD/1M overrides from ~/.factory-kit/config.toml."""
    cfg = load_global_config()
    raw = cfg.get("pricing")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, float]] = {}
    for model_key, entry in raw.items():
        key = str(model_key or "").strip()
        if not key or not isinstance(entry, dict):
            continue
        parsed: dict[str, float] = {}
        for field in ("input", "cache_write", "cache_read", "output"):
            val = entry.get(field)
            if isinstance(val, (int, float)) and float(val) >= 0:
                parsed[field] = float(val)
        if "input" in parsed or "output" in parsed:
            out[key] = parsed
    return out


def save_global_config(cfg: dict[str, Any]) -> Path:
    home = get_home_dir()
    home.mkdir(parents=True, exist_ok=True)
    cfg_path = get_config_path()
    lines: list[str] = []
    db_url = cfg.get("database_url")
    if db_url:
        lines.append(f"database_url = {_toml_quote(str(db_url))}")
        lines.append("")

    for section_name in ("server", "herdr", "verify", "dispatch"):
        section = cfg.get(section_name)
        if isinstance(section, dict) and section:
            lines.append(f"[{section_name}]")
            for key, val in section.items():
                if val is not None and not isinstance(val, dict):
                    lines.append(f"{key} = {_toml_value(val)}")
            lines.append("")

    runtimes = cfg.get("runtimes")
    if isinstance(runtimes, dict):
        for rt_id, rt_cfg in runtimes.items():
            if not isinstance(rt_cfg, dict) or not rt_cfg:
                continue
            key_label = rt_id if re.match(r"^[A-Za-z0-9_-]+$", str(rt_id)) else _toml_quote(str(rt_id))
            lines.append(f"[runtimes.{key_label}]")
            nested_env: dict[str, Any] | None = None
            for key, val in rt_cfg.items():
                if val is None or key == "id":
                    continue
                if key == "env" and isinstance(val, dict):
                    if val:
                        nested_env = val
                    continue
                if isinstance(val, dict):
                    continue
                lines.append(f"{key} = {_toml_value(val)}")
            lines.append("")
            if nested_env:
                lines.append(f"[runtimes.{key_label}.env]")
                for ek, ev in nested_env.items():
                    if ev is not None:
                        lines.append(f"{ek} = {_toml_value(ev)}")
                lines.append("")

    machines = cfg.get("machines")
    if isinstance(machines, dict):
        for m_id, m_cfg in machines.items():
            if not isinstance(m_cfg, dict) or not m_cfg:
                continue
            key_label = m_id if re.match(r"^[A-Za-z0-9_-]+$", str(m_id)) else _toml_quote(str(m_id))
            lines.append(f"[machines.{key_label}]")
            for key, val in m_cfg.items():
                if val is None or key == "id" or isinstance(val, dict):
                    continue
                lines.append(f"{key} = {_toml_value(val)}")
            lines.append("")

    for proj in cfg.get("projects", []):
        lines.append("[[projects]]")
        for key in ("slug", "name", "root_path", "stack", "forge", "base_branch"):
            if proj.get(key) is not None:
                lines.append(f"{key} = {_toml_quote(str(proj[key]))}")
        lines.append("")

    content = "\n".join(lines).rstrip() + "\n" if lines else ""
    tmp = cfg_path.with_suffix(".toml.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, cfg_path)
    return cfg_path


def get_database_url() -> str:
    env_url = os.environ.get("FACTORY_KIT_DATABASE_URL")
    if env_url:
        return env_url
    cfg = load_global_config()
    if cfg.get("database_url"):
        return str(cfg["database_url"])
    db_path = get_home_dir() / "factory.db"
    return f"sqlite:///{db_path}"


def register_project_in_config(entry: dict[str, str]) -> Path:
    cfg = load_global_config()
    projects: list[dict[str, Any]] = list(cfg.get("projects", []))
    norm_root = str(Path(entry["root_path"]).resolve())
    new_entry = {
        "slug": entry["slug"],
        "name": entry["name"],
        "root_path": norm_root,
        "stack": entry["stack"],
        "forge": entry["forge"],
        "base_branch": entry["base_branch"],
    }
    replaced = False
    for idx, existing in enumerate(projects):
        if existing.get("slug") == new_entry["slug"] or str(Path(str(existing.get("root_path", ""))).resolve()) == norm_root:
            projects[idx] = new_entry
            replaced = True
            break
    if not replaced:
        projects.append(new_entry)
    cfg["projects"] = projects
    return save_global_config(cfg)


COMMON_ESCALATE_GLOBS = [
    "*auth*",
    "*rbac*",
    "*permission*",
    "*session*",
    "*jwt*",
    "*billing*",
    "*invoice*",
    "*payment*",
    "*webhook*",
    ".github/workflows/**",
    ".gitlab-ci.yml",
    "azure-pipelines*.yml",
    "*Dockerfile*",
    "*docker-compose*",
    "*compose*.yml",
]

STACK_PRESETS: dict[str, dict[str, Any]] = {
    "python-ts": {
        "stack": "python-ts",
        "base_branch": "origin/dev",
        "e2e_enabled": True,
        "ui_globs": [
            "frontend/**/*.tsx",
            "frontend/**/*.css",
            "frontend/src/**/i18n/**",
            "frontend/index.html",
            "frontend/public/**",
        ],
        "escalate_globs": COMMON_ESCALATE_GLOBS
        + [
            "backend/app/core/config.py",
            "backend/app/mcp/**",
            "backend/app/api/**/*marketplace*",
            "backend/app/services/**/*marketplace*",
            "backend/app/api/**/*public*",
            "backend/app/services/**/*public*",
        ],
        "security_review_extra_globs": [
            "backend/app/api/routes/admin*",
            "backend/app/api/routes/users.py",
            "backend/app/services/admin*",
            "backend/app/services/identity/**",
            "frontend/src/routes/admin/**",
        ],
        "migration_or_model_globs": [
            "backend/alembic/**",
            "backend/app/models/**",
        ],
        "test_ignore_globs": [
            "**/tests/**",
            "**/*.test.ts",
            "**/*.test.tsx",
            "**/*.spec.ts",
            "**/*.spec.tsx",
            "**/conftest.py",
            "frontend/tests/**",
        ],
        "adr_dir": "docs/adr",
        "adr_readme": "docs/adr/README.md",
        "adr_template": "docs/adr/TEMPLATE.md",
        "verify": {
            "kind": "python-ts",
            "vitest_workers": "50%",
            "sequential_components": True,
            "timeout": 900,
        },
    },
    "dotnet": {
        "stack": "dotnet",
        "base_branch": "origin/dev",
        "e2e_enabled": False,
        "ui_globs": [
            "**/*.razor",
            "**/*.css",
            "**/*.scss",
            "**/*.js",
            "**/wwwroot/**",
        ],
        "escalate_globs": COMMON_ESCALATE_GLOBS
        + [
            "**/Program.cs",
            "**/appsettings*.json",
            "**/Services/Payment/**",
            "**/Services/Auth/**",
        ],
        "security_review_extra_globs": [
            "**/Controllers/**",
            "**/Hubs/**",
            "**/Services/External/**",
            "**/Data/**",
            "**/Migrations/**",
        ],
        "migration_or_model_globs": [
            "**/Migrations/**",
            "**/Models/**",
            "**/Entities/**",
        ],
        "test_ignore_globs": [
            "tests/**",
            "**/*Tests.cs",
            "**/*Test.cs",
        ],
        "adr_dir": "docs/adr",
        "adr_readme": "docs/adr/README.md",
        "adr_template": "docs/adr/TEMPLATE.md",
        "verify": {
            "kind": "dotnet",
            "timeout": 900,
        },
    },
    "generic": {
        "stack": "generic",
        "base_branch": "origin/main",
        "e2e_enabled": False,
        "ui_globs": [
            "src/**/*.tsx",
            "src/**/*.jsx",
            "src/**/*.vue",
            "src/**/*.svelte",
            "src/**/*.css",
        ],
        "escalate_globs": list(COMMON_ESCALATE_GLOBS),
        "security_review_extra_globs": [
            "**/migrations/**",
            "**/api/**",
            "**/routes/**",
        ],
        "migration_or_model_globs": [
            "**/migrations/**",
            "**/alembic/**",
            "**/models/**",
        ],
        "test_ignore_globs": [
            "tests/**",
            "test/**",
            "**/*.test.*",
            "**/*.spec.*",
        ],
        "adr_dir": "docs/adr",
        "adr_readme": "docs/adr/README.md",
        "adr_template": "docs/adr/TEMPLATE.md",
        "verify": {
            "kind": "generic",
            "commands": [],
            "timeout": 600,
        },
    },
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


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


def _read_token_from_env_file(path: Path, var_name: str) -> str | None:
    if not var_name or not path.exists() or not path.is_file():
        return None
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(var_name)}\s*=\s*(.*)$")
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        m = pattern.match(line)
        if not m:
            continue
        raw_val = m.group(1).strip()
        if not raw_val:
            return None
        try:
            parts = shlex.split(raw_val, comments=True)
        except ValueError:
            return None
        if len(parts) == 1 and parts[0]:
            return parts[0]
        return None
    return None


def resolve_tracker_token(
    tracker_cfg: dict[str, Any],
    project_slug: str | None = None,
    *,
    repo_root: Path | None = None,
) -> str | None:
    """Resolve tracker API token from env var, optional repo token_file, or ~/.factory-kit/credentials.toml."""
    provider = str(tracker_cfg.get("provider") or "").strip().lower()
    default_env_map = {
        "clickup": "CLICKUP_API_TOKEN",
        "linear": "LINEAR_API_KEY",
        "jira": "JIRA_API_TOKEN",
        "monday": "MONDAY_API_TOKEN",
    }
    token_env = str(tracker_cfg.get("token_env") or default_env_map.get(provider, "")).strip()
    if token_env:
        env_val = os.environ.get(token_env, "").strip()
        if env_val:
            return env_val

    fallback_env = default_env_map.get(provider)
    if fallback_env and fallback_env != token_env:
        env_val = os.environ.get(fallback_env, "").strip()
        if env_val:
            return env_val

    token_file = str(tracker_cfg.get("token_file") or "").strip()
    if token_file and token_env:
        tf_path = Path(token_file).expanduser()
        if not tf_path.is_absolute() and repo_root is not None:
            tf_path = (repo_root / tf_path).resolve()
        file_val = _read_token_from_env_file(tf_path, token_env)
        if file_val:
            return file_val
        if fallback_env and fallback_env != token_env:
            file_val = _read_token_from_env_file(tf_path, fallback_env)
            if file_val:
                return file_val

    creds_path = get_credentials_path()
    if not creds_path.exists():
        return None
    try:
        with creds_path.open("rb") as fh:
            creds = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return None

    tracker_section = creds.get("tracker")
    if isinstance(tracker_section, dict):
        if project_slug:
            proj_entry = tracker_section.get(project_slug)
            if isinstance(proj_entry, dict) and str(proj_entry.get("token") or "").strip():
                return str(proj_entry["token"]).strip()
            if isinstance(proj_entry, str) and proj_entry.strip():
                return proj_entry.strip()
        if provider:
            prov_entry = tracker_section.get(provider)
            if isinstance(prov_entry, dict) and str(prov_entry.get("token") or "").strip():
                return str(prov_entry["token"]).strip()
            if isinstance(prov_entry, str) and prov_entry.strip():
                return prov_entry.strip()

    if provider:
        top_entry = creds.get(provider)
        if isinstance(top_entry, dict) and str(top_entry.get("token") or "").strip():
            return str(top_entry["token"]).strip()
        if isinstance(top_entry, str) and top_entry.strip():
            return top_entry.strip()
    return None
