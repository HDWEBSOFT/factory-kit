"""Shared tokenization, directory filters, stem phrases, and glob matching for affected tests."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        ".venv_py312",
        "venv",
        "__pycache__",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "dist",
        "build",
    }
)

GENERIC_SUFFIXES: tuple[str, ...] = (
    "_repository",
    "_repositories",
    "_repo",
    "_service",
    "_services",
    "_router",
    "_routes",
    "_route",
    "_schema",
    "_schemas",
    "_endpoint",
    "_endpoints",
    "_model",
    "_models",
    "_utils",
    "_util",
    "_helper",
    "_helpers",
    "_handler",
    "_handlers",
    "_controller",
    "_controllers",
    "_api",
    "_views",
    "_view",
    "_client",
    "_adapter",
    "_adapters",
    "_tasks",
    "_task",
)

STOPWORDS: frozenset[str] = frozenset(
    {
        "init",
        "main",
        "base",
        "common",
        "core",
        "config",
        "settings",
        "types",
        "type",
        "index",
        "app",
        "db",
        "session",
        "model",
        "models",
        "schema",
        "schemas",
        "service",
        "services",
        "repository",
        "repositories",
        "repo",
        "route",
        "routes",
        "router",
        "api",
        "util",
        "utils",
        "helper",
        "helpers",
        "conftest",
        "test",
        "tests",
        "py",
        "json",
        "toml",
        "yaml",
        "yml",
        "md",
        "txt",
        "env",
        "alembic",
        "version",
        "versions",
        "migration",
        "migrations",
        "v1",
        "v2",
        "internal",
        "public",
        "admin",
        "src",
        "backend",
        "frontend",
        "add",
        "create",
        "update",
        "drop",
        "alter",
        "fix",
        "table",
        "column",
        "columns",
        "indexes",
        "constraint",
    }
)


def _should_skip_parts(rel_parts: tuple[str, ...]) -> bool:
    for part in rel_parts:
        if part in SKIP_DIRS or part.startswith(".venv"):
            return True
    return False


def _singularize(tok: str) -> str:
    if len(tok) <= 3:
        return tok
    if tok.endswith("ies") and len(tok) > 4:
        return tok[:-3] + "y"
    if tok.endswith("ses") and len(tok) > 4:
        return tok[:-2]
    if tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def _tokenize(text: str) -> list[str]:
    raw = [t for t in re.split(r"[^a-z0-9]+", text.lower()) if t]
    return [_singularize(t) for t in raw]


def _extract_stem_phrases(rel_posix: str) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    """Return (standard_phrases, migration_phrases) for stem/domain fallback matching."""
    p = Path(rel_posix)
    parts_lower = [part.lower() for part in p.parts]
    stem = p.stem.lower()

    # Alembic migration files: alembic/versions/<rev>_<slug>.py
    if "versions" in parts_lower and ("alembic" in parts_lower or "migrations" in parts_lower):
        # Drop leading revision hash token (hex/digits)
        raw_tokens = [t for t in re.split(r"[^a-z0-9]+", stem) if t]
        if raw_tokens and re.fullmatch(r"[0-9a-f]{6,}|[0-9]+", raw_tokens[0]):
            raw_tokens = raw_tokens[1:]
        norm = [_singularize(t) for t in raw_tokens if len(t) >= 3 and _singularize(t) not in STOPWORDS]
        return [], ([tuple(dict.fromkeys(norm))] if norm else [])

    # Strip generic suffixes from file stem
    cleaned_stem = stem
    changed = True
    while changed:
        changed = False
        for suf in GENERIC_SUFFIXES:
            if cleaned_stem.endswith(suf) and len(cleaned_stem) > len(suf):
                cleaned_stem = cleaned_stem[: -len(suf)]
                changed = True
                break

    phrases: list[tuple[str, ...]] = []
    stem_tokens = [t for t in _tokenize(cleaned_stem) if len(t) >= 3 and t not in STOPWORDS]
    if stem_tokens:
        phrases.append(tuple(dict.fromkeys(stem_tokens)))

    # If file is inside a domain subfolder (e.g. app/services/marketplace/listing.py or __init__.py),
    # also consider the parent domain folder when stem is generic or when combined with stem.
    parent_name = p.parent.name.lower() if p.parent.name else ""
    if parent_name:
        parent_tokens = [t for t in _tokenize(parent_name) if len(t) >= 3 and t not in STOPWORDS]
        if parent_tokens and not stem_tokens:
            phrases.append(tuple(dict.fromkeys(parent_tokens)))

    return phrases, []


def _match_always_include(all_files: list[str], patterns: list[str] | None) -> list[str]:
    if not patterns:
        return []
    matched: list[str] = []
    seen: set[str] = set()
    for pat in patterns:
        clean = str(pat).strip().lstrip("./")
        if not clean:
            continue
        for f in all_files:
            if f in seen:
                continue
            if f == clean or fnmatch.fnmatch(f, clean) or fnmatch.fnmatch(Path(f).name, clean):
                seen.add(f)
                matched.append(f)
    return matched
