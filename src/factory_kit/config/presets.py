"""Stack policy presets, default tracker configuration, and dict deep-merge helper."""

from __future__ import annotations

import copy
from typing import Any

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
