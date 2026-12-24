"""Configuration, stack presets, repo auto-detection, and ~/.factory-kit/config.toml."""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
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
    "binary": "herdr",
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


def save_global_config(cfg: dict[str, Any]) -> Path:
    home = get_home_dir()
    home.mkdir(parents=True, exist_ok=True)
    cfg_path = get_config_path()
    lines: list[str] = []
    db_url = cfg.get("database_url")
    if db_url:
        lines.append(f"database_url = {_toml_quote(str(db_url))}")
        lines.append("")

    for section_name in ("server", "herdr", "verify"):
        section = cfg.get(section_name)
        if isinstance(section, dict) and section:
            lines.append(f"[{section_name}]")
            for key, val in section.items():
                if val is not None:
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
