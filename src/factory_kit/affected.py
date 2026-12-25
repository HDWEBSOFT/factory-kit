"""Affected test discovery for fast per-task verification (Python AST/stem + Vitest related)."""

from __future__ import annotations

import ast
import fnmatch
import re
from collections import deque
from pathlib import Path
from typing import Any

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

PY_HUB_LEAF_NAMES: frozenset[str] = frozenset(
    {
        "main",
        "conftest",
        "router",
        "asgi",
        "wsgi",
        "app",
    }
)

PY_HUB_MODULES: frozenset[str] = frozenset(
    {
        "app",
        "app.main",
        "app.api",
        "app.api.router",
        "app.api.routes",
        "app.models",
        "app.schemas",
        "app.services",
        "app.repositories",
        "app.core",
        "app.db",
        "app.db.session",
        "app.security",
        "tests",
        "tests.conftest",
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

VITEST_RELATED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".mts",
        ".cts",
        ".css",
        ".scss",
        ".sass",
        ".less",
        ".json",
        ".svg",
        ".vue",
        ".svelte",
    }
)

VITEST_CONFIG_BASENAMES: frozenset[str] = frozenset(
    {
        "package.json",
        "package-lock.json",
        "tsconfig.json",
        "tsconfig.app.json",
        "tsconfig.node.json",
        "vite.config.ts",
        "vite.config.js",
        "vitest.config.ts",
        "vitest.config.js",
        "eslint.config.js",
        "eslint.config.mjs",
    }
)


def _should_skip_parts(rel_parts: tuple[str, ...]) -> bool:
    for part in rel_parts:
        if part in SKIP_DIRS or part.startswith(".venv"):
            return True
    return False


def _is_pytest_file(rel_posix: str) -> bool:
    p = Path(rel_posix)
    if p.suffix != ".py":
        return False
    name = p.name
    if not (name.startswith("test_") or name.endswith("_test.py")):
        return False
    return "tests" in p.parts or p.parts[0] == "tests"


def _list_pytest_files(comp_dir: Path) -> list[str]:
    tests_root = comp_dir / "tests"
    if not tests_root.exists():
        return []
    out: list[str] = []
    for path in tests_root.rglob("*.py"):
        rel = path.relative_to(comp_dir)
        if _should_skip_parts(rel.parts):
            continue
        rel_posix = rel.as_posix()
        if _is_pytest_file(rel_posix):
            out.append(rel_posix)
    return sorted(out)


def _path_to_module(rel_posix: str) -> str:
    p = Path(rel_posix)
    parts = list(p.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _extract_imported_modules(py_file: Path, current_mod: str, is_package: bool) -> set[str]:
    try:
        source = py_file.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=str(py_file))
    except (OSError, SyntaxError, ValueError):
        return set()

    pkg_parts = current_mod.split(".") if is_package else current_mod.split(".")[:-1]
    imports: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name:
                    imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = ""
            if node.level and node.level > 0:
                up = node.level - 1
                if up <= len(pkg_parts):
                    prefix = pkg_parts[: len(pkg_parts) - up] if up > 0 else list(pkg_parts)
                    if node.module:
                        base = ".".join([*prefix, node.module]) if prefix else node.module
                    else:
                        base = ".".join(prefix)
            elif node.module:
                base = node.module

            if base:
                imports.add(base)
                for alias in node.names:
                    if alias.name and alias.name != "*":
                        imports.add(f"{base}.{alias.name}")
    return imports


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


def discover_affected_pytest_targets(
    comp_dir: Path,
    changed_rel_files: list[str],
    *,
    always_include: list[str] | None = None,
    max_depth: int = 2,
) -> dict[str, Any]:
    """Discover pytest test files affected by `changed_rel_files` inside a Python component.

    Combines:
    1. Direct changed test files
    2. Static AST reverse import graph (stopping at hub entrypoints like `app.main` / `conftest`)
    3. Word-boundary stem/domain matching (to catch FastAPI TestClient endpoint tests)
    4. Optional `always_include` globs from `factory/config.json`
    """
    comp_root = comp_dir.expanduser().resolve()
    all_tests = _list_pytest_files(comp_root)
    all_tests_set = set(all_tests)

    norm_changed: list[str] = []
    seen_ch: set[str] = set()
    for raw in changed_rel_files:
        rel = str(raw).strip().replace("\\", "/").lstrip("./")
        if rel and rel not in seen_ch:
            seen_ch.add(rel)
            norm_changed.append(rel)

    direct_tests = sorted(f for f in norm_changed if f in all_tests_set)
    always_tests = _match_always_include(all_tests, always_include)

    non_test_changed = [f for f in norm_changed if f not in all_tests_set]
    changed_py_non_test = [f for f in non_test_changed if f.endswith(".py")]

    # Build AST reverse import graph only when non-test Python files changed
    import_graph_tests: set[str] = set()
    if changed_py_non_test and all_tests:
        mod_to_file: dict[str, str] = {}
        file_to_mod: dict[str, str] = {}
        reverse_imports: dict[str, set[str]] = {}
        test_mods: dict[str, str] = {}
        direct_test_importers: dict[str, set[str]] = {}
        non_test_importers: dict[str, set[str]] = {}

        for py_path in comp_root.rglob("*.py"):
            rel = py_path.relative_to(comp_root)
            if _should_skip_parts(rel.parts):
                continue
            # Skip large migration history files for AST parsing speed
            if "versions" in rel.parts and ("alembic" in rel.parts or "migrations" in rel.parts):
                continue
            rel_posix = rel.as_posix()
            mod = _path_to_module(rel_posix)
            if not mod:
                continue
            file_to_mod[rel_posix] = mod
            mod_to_file[mod] = rel_posix
            if rel_posix in all_tests_set:
                test_mods[mod] = rel_posix

        for rel_posix, mod in file_to_mod.items():
            py_path = comp_root / rel_posix
            is_pkg = Path(rel_posix).name == "__init__.py"
            is_test = rel_posix in all_tests_set
            for imp in _extract_imported_modules(py_path, mod, is_pkg):
                # Match exact module or its parent module if present in repo
                candidates = [imp]
                if "." in imp:
                    candidates.append(imp.rsplit(".", 1)[0])
                for cand in candidates:
                    if cand in mod_to_file and cand != mod:
                        reverse_imports.setdefault(cand, set()).add(mod)
                        if is_test:
                            direct_test_importers.setdefault(cand, set()).add(rel_posix)
                        else:
                            non_test_importers.setdefault(cand, set()).add(mod)

        # Compute dynamic hub threshold so framework barrels / enum modules don't explode BFS
        hub_test_threshold = max(35, int(len(all_tests) * 0.15))

        def _is_hub(mod_name: str) -> bool:
            if mod_name in PY_HUB_MODULES:
                return True
            leaf = mod_name.rsplit(".", 1)[-1]
            if leaf in PY_HUB_LEAF_NAMES:
                return True
            rel_f = mod_to_file.get(mod_name, "")
            if rel_f.endswith("/__init__.py") and len(non_test_importers.get(mod_name, ())) >= 12:
                return True
            if len(direct_test_importers.get(mod_name, ())) >= hub_test_threshold:
                return True
            if len(non_test_importers.get(mod_name, ())) >= 20:
                return True
            return False

        seed_mods: list[str] = []
        for rel_posix in changed_py_non_test:
            mod = file_to_mod.get(rel_posix) or _path_to_module(rel_posix)
            if mod:
                seed_mods.append(mod)

        visited: set[str] = set(seed_mods)
        queue: deque[tuple[str, int]] = deque((m, 0) for m in seed_mods)
        eff_depth = max(0, int(max_depth))

        while queue:
            cur_mod, depth = queue.popleft()
            # Always collect tests that directly import this module
            for test_rel in direct_test_importers.get(cur_mod, ()):
                import_graph_tests.add(test_rel)
            if depth >= eff_depth:
                continue
            # Do not propagate further upward through broad hub modules (including broad seed hubs like enums/models)
            if _is_hub(cur_mod):
                continue
            for importer_mod in non_test_importers.get(cur_mod, ()):
                if importer_mod in visited:
                    continue
                if _is_hub(importer_mod):
                    continue
                visited.add(importer_mod)
                queue.append((importer_mod, depth + 1))

    # Stem / domain fallback matching (catches TestClient API tests & migrations)
    stem_matched_tests: set[str] = set()
    if non_test_changed and all_tests:
        test_tokens_map: dict[str, set[str]] = {t: set(_tokenize(t)) for t in all_tests}
        std_phrases: list[tuple[str, ...]] = []
        mig_phrases: list[tuple[str, ...]] = []
        for rel_posix in non_test_changed:
            if not (rel_posix.endswith(".py") or rel_posix.endswith(".sql") or rel_posix.endswith(".html")):
                continue
            sp, mp = _extract_stem_phrases(rel_posix)
            std_phrases.extend(sp)
            mig_phrases.extend(mp)

        for phrase in dict.fromkeys(std_phrases):
            for t_rel, t_toks in test_tokens_map.items():
                if all(tok in t_toks for tok in phrase):
                    stem_matched_tests.add(t_rel)

        for phrase in dict.fromkeys(mig_phrases):
            needed = min(2, len(phrase))
            for t_rel, t_toks in test_tokens_map.items():
                if "migration" not in t_toks and "schema" not in t_toks:
                    continue
                hits = sum(1 for tok in phrase if tok in t_toks)
                if hits >= needed:
                    stem_matched_tests.add(t_rel)

    selected = sorted(set(direct_tests) | import_graph_tests | stem_matched_tests | set(always_tests))
    return {
        "mode": "affected",
        "total_test_files": len(all_tests),
        "selected_count": len(selected),
        "targets": selected,
        "changed_files": norm_changed,
        "reasons": {
            "direct": len(direct_tests),
            "import_graph": len(import_graph_tests),
            "stem_match": len(stem_matched_tests),
            "always_include": len(always_tests),
        },
    }


def discover_affected_vitest_targets(
    comp_dir: Path,
    changed_rel_files: list[str],
    *,
    always_include: list[str] | None = None,
) -> dict[str, Any]:
    """Resolve existing changed frontend files for `vitest related`."""
    comp_root = comp_dir.expanduser().resolve()
    related_inputs: list[str] = []
    seen: set[str] = set()

    for raw in changed_rel_files:
        rel = str(raw).strip().replace("\\", "/").lstrip("./")
        if not rel or rel in seen:
            continue
        p = Path(rel)
        if p.name in VITEST_CONFIG_BASENAMES:
            continue
        if p.suffix.lower() not in VITEST_RELATED_EXTENSIONS:
            continue
        if not (comp_root / rel).is_file():
            continue
        seen.add(rel)
        related_inputs.append(rel)

    always_targets: list[str] = []
    if always_include:
        all_fe_tests: list[str] = []
        for path in comp_root.rglob("*"):
            if not path.is_file():
                continue
            rel_p = path.relative_to(comp_root)
            if _should_skip_parts(rel_p.parts):
                continue
            name = path.name
            if re.search(r"\.(test|spec)\.(ts|tsx|js|jsx|mts|mjs)$", name):
                all_fe_tests.append(rel_p.as_posix())
        always_targets = _match_always_include(sorted(all_fe_tests), always_include)
        for item in always_targets:
            if item not in seen:
                seen.add(item)
                related_inputs.append(item)

    return {
        "mode": "vitest-related",
        "related_inputs": related_inputs,
        "selected_count": len(related_inputs),
        "always_include": always_targets,
        "changed_files": list(changed_rel_files),
    }


# ---------------------------------------------------------------------------
# .NET / C# affected test class discovery (`dotnet test --filter`)
# ---------------------------------------------------------------------------

DOTNET_SKIP_DIRS: frozenset[str] = frozenset({"bin", "obj", ".git", "node_modules", ".vs", ".worktrees"})

DOTNET_GENERIC_IDENTIFIERS: frozenset[str] = frozenset(
    {
        "Program",
        "Startup",
        "Extensions",
        "ServiceCollectionExtensions",
        "Constants",
        "Helpers",
        "Options",
        "Settings",
        "Configuration",
        "Model",
        "Models",
        "Entity",
        "Entities",
        "Result",
        "Response",
        "Request",
        "Context",
        "DbContext",
        "Tests",
        "Test",
        "Base",
        "Common",
        "Shared",
        "Utils",
        "Helper",
    }
)

_CS_TYPE_DECL_RE = re.compile(
    r"\b(?:class|record(?:\s+(?:class|struct))?|struct|interface|enum)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_CS_CLASS_DECL_RE = re.compile(r"\bclass\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_CS_TEST_ATTR_RE = re.compile(r"\[\s*(?:Fact|Theory|Test|TestMethod|SkippableFact|SkippableTheory)\b")


def _cs_is_skipped(rel_parts: tuple[str, ...]) -> bool:
    return any(p in DOTNET_SKIP_DIRS for p in rel_parts)


def _extract_cs_test_classes(cs_file: Path) -> list[str]:
    try:
        text = cs_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    stem = cs_file.stem
    is_named_test = stem.endswith(("Tests", "Test"))
    if not is_named_test and not _CS_TEST_ATTR_RE.search(text):
        return []
    classes = list(dict.fromkeys(_CS_CLASS_DECL_RE.findall(text)))
    if not classes:
        return [stem] if is_named_test else []
    # Prefer classes matching the file stem or ending with Test(s) to avoid nested helper DTOs
    preferred = [c for c in classes if c == stem or c.endswith(("Tests", "Test"))]
    return preferred or [classes[0]]


def _extract_cs_declared_types(cs_file: Path) -> list[str]:
    try:
        text = cs_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for ident in _CS_TYPE_DECL_RE.findall(text):
        if len(ident) < 5 or ident in DOTNET_GENERIC_IDENTIFIERS or ident in seen:
            continue
        seen.add(ident)
        found.append(ident)
    return found


def _pascal_from_stem(stem: str) -> str:
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", stem) if p]
    return "".join(p[:1].upper() + p[1:] for p in parts)


def _dotnet_stem_tokens(stem: str) -> list[str]:
    # Split PascalCase / camelCase / kebab-case / snake_case into normalized tokens
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", stem)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", spaced)
    toks = [_singularize(t) for t in re.split(r"[^a-zA-Z0-9]+", spaced.lower()) if t]
    return [t for t in toks if len(t) >= 3 and t not in STOPWORDS]


def discover_affected_dotnet_tests(
    worktree: Path,
    test_project: str,
    changed_files: list[str],
    *,
    always_include: list[str] | None = None,
    max_classes: int = 80,
) -> dict[str, Any]:
    """Discover affected C# test classes for `dotnet test --filter` from git diff files.

    Combines:
    1. Direct changed test files under the test project
    2. Symbol references in test files to types declared in changed `.cs` / `.razor` / test fixture files
    3. Word-boundary stem matching on test file names
    4. Optional `always_include` class names / globs
    """
    wt = worktree.expanduser().resolve()
    proj_path = wt / test_project
    test_dir = proj_path.parent if proj_path.is_file() or str(test_project).endswith(".csproj") else proj_path
    if not test_dir.exists():
        return {
            "mode": "affected",
            "total_test_files": 0,
            "selected_test_files": 0,
            "selected_classes": [],
            "filter_expr": "",
            "reasons": {"direct": 0, "symbol_ref": 0, "stem_match": 0, "always_include": 0},
            "capped": False,
        }

    test_files: dict[str, list[str]] = {}
    test_texts: dict[str, str] = {}
    for cs_path in sorted(test_dir.rglob("*.cs")):
        rel_to_wt = cs_path.relative_to(wt)
        if _cs_is_skipped(rel_to_wt.parts):
            continue
        classes = _extract_cs_test_classes(cs_path)
        if classes:
            rel_posix = rel_to_wt.as_posix()
            test_files[rel_posix] = classes
            try:
                test_texts[rel_posix] = cs_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                test_texts[rel_posix] = ""

    norm_changed = list(dict.fromkeys(str(f).strip().replace("\\", "/").lstrip("./") for f in changed_files if str(f).strip()))
    all_test_rel = sorted(test_files.keys())

    direct_files: set[str] = set()
    symbol_files: set[str] = set()
    stem_files: set[str] = set()
    always_files: set[str] = set()
    always_classes: set[str] = set()

    for pat in always_include or []:
        clean = str(pat).strip()
        if not clean:
            continue
        matched_any = False
        for t_rel, t_classes in test_files.items():
            if fnmatch.fnmatch(t_rel, clean) or fnmatch.fnmatch(Path(t_rel).name, clean):
                always_files.add(t_rel)
                matched_any = True
            elif any(fnmatch.fnmatch(c, clean) for c in t_classes):
                always_files.add(t_rel)
                matched_any = True
        if not matched_any and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", clean):
            always_classes.add(clean)

    search_idents: set[str] = set()
    stem_phrases: list[tuple[str, ...]] = []

    for rel in norm_changed:
        if rel in test_files:
            direct_files.add(rel)
            continue
        full_p = wt / rel
        suffix = full_p.suffix.lower()
        if suffix not in {".cs", ".razor", ".js", ".mjs", ".ts"}:
            continue
        stem = full_p.stem
        if suffix == ".cs" and full_p.is_file():
            for ident in _extract_cs_declared_types(full_p):
                search_idents.add(ident)
                # Strip leading `I` from interfaces (`IFooRepo` -> `FooRepo`) and vice versa
                if len(ident) >= 6 and ident.startswith("I") and ident[1:2].isupper():
                    search_idents.add(ident[1:])
        pascal = _pascal_from_stem(stem)
        if len(pascal) >= 5 and pascal not in DOTNET_GENERIC_IDENTIFIERS:
            search_idents.add(pascal)

        toks = _dotnet_stem_tokens(stem)
        if len(toks) >= 2:
            stem_phrases.append(tuple(dict.fromkeys(toks)))
        elif len(toks) == 1 and len(toks[0]) >= 5:
            stem_phrases.append((toks[0],))

    if search_idents and test_texts:
        # Single compiled word-boundary regex for all changed type identifiers
        ident_re = re.compile(r"\b(?:" + "|".join(re.escape(i) for i in sorted(search_idents)) + r")\b")
        for t_rel, text in test_texts.items():
            if t_rel in direct_files:
                continue
            if ident_re.search(text):
                symbol_files.add(t_rel)

    if stem_phrases and all_test_rel:
        test_tok_map = {t_rel: set(_dotnet_stem_tokens(Path(t_rel).stem)) for t_rel in all_test_rel}
        for phrase in dict.fromkeys(stem_phrases):
            for t_rel, t_toks in test_tok_map.items():
                if t_rel in direct_files or t_rel in symbol_files:
                    continue
                if all(tok in t_toks for tok in phrase):
                    stem_files.add(t_rel)

    # Prioritize direct + always first, then symbol_ref, then stem_match when capping
    ordered_classes: list[str] = []
    seen_cls: set[str] = set()

    def _add_file_classes(files_set: set[str]) -> None:
        for t_rel in sorted(files_set):
            for cls in test_files.get(t_rel, ()):
                if cls not in seen_cls:
                    seen_cls.add(cls)
                    ordered_classes.append(cls)

    _add_file_classes(direct_files)
    _add_file_classes(always_files)
    for cls in sorted(always_classes):
        if cls not in seen_cls:
            seen_cls.add(cls)
            ordered_classes.append(cls)
    _add_file_classes(symbol_files)
    _add_file_classes(stem_files)

    capped = len(ordered_classes) > max_classes
    selected_classes = ordered_classes[:max_classes]
    filter_expr = "|".join(f"FullyQualifiedName~{cls}" for cls in selected_classes)
    selected_files = direct_files | symbol_files | stem_files | always_files

    return {
        "mode": "affected",
        "total_test_files": len(all_test_rel),
        "selected_test_files": len(selected_files),
        "selected_classes": selected_classes,
        "filter_expr": filter_expr,
        "reasons": {
            "direct": len(direct_files),
            "symbol_ref": len(symbol_files),
            "stem_match": len(stem_files),
            "always_include": len(always_files) + len(always_classes),
        },
        "capped": capped,
    }


# ---------------------------------------------------------------------------
# Fast JS/TS static affected test discovery (for Vitest workspaces / monorepos)
# ---------------------------------------------------------------------------

JS_SOURCE_EXTENSIONS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".astro")
_JS_TEST_FILE_RE = re.compile(r"\.(?:test|spec)\.(?:ts|tsx|js|jsx|mjs|cjs|mts|cts)$")
_JS_IMPORT_RE = re.compile(
    r"""(?:from\s+|import\s*\(\s*|require\s*\(\s*|import\s+)['"]([^'"]+)['"]"""
)


def _is_js_test_file(rel_posix: str, exclude_globs: list[str] | None = None) -> bool:
    if not _JS_TEST_FILE_RE.search(rel_posix):
        return False
    p = Path(rel_posix)
    if any(part in {"e2e", "evidence", "playwright"} for part in p.parts):
        return False
    for pat in exclude_globs or []:
        if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(p.name, pat):
            return False
    return True


def _resolve_js_import(
    importer_rel: str,
    spec: str,
    known_files: set[str],
) -> str | None:
    """Resolve relative or `@/` TypeScript/ESM import specifiers to a repo-relative file path."""
    if spec.startswith("."):
        base_dir = Path(importer_rel).parent
        raw_target = (base_dir / spec).as_posix()
        # Normalize `..` segments safely via PurePosixPath-like stack
        parts: list[str] = []
        for seg in raw_target.split("/"):
            if not seg or seg == ".":
                continue
            if seg == "..":
                if parts:
                    parts.pop()
            else:
                parts.append(seg)
        cand_base = "/".join(parts)
    elif spec.startswith("@/"):
        cand_base = "src/" + spec[2:]
    else:
        return None

    # Strip `.js` / `.mjs` / `.cjs` for NodeNext ESM TypeScript imports (`../lib/rbac.js` -> `src/lib/rbac.ts`)
    stems = [cand_base]
    for js_ext in (".js", ".mjs", ".cjs", ".jsx"):
        if cand_base.endswith(js_ext):
            stems.append(cand_base[: -len(js_ext)])

    for s in stems:
        if s in known_files:
            return s
        for ext in JS_SOURCE_EXTENSIONS:
            if f"{s}{ext}" in known_files:
                return f"{s}{ext}"
        for idx in ("index.ts", "index.tsx", "index.js", "index.mjs"):
            if f"{s}/{idx}" in known_files:
                return f"{s}/{idx}"
    return None


def discover_affected_js_tests(
    comp_dir: Path,
    changed_rel_files: list[str],
    *,
    external_package_tokens: list[str] | None = None,
    exclude_globs: list[str] | None = None,
    always_include: list[str] | None = None,
    max_depth: int = 2,
    max_indirect: int = 80,
) -> dict[str, Any]:
    """Fast static affected test discovery for JS/TS Vitest workspaces (no Vite transform crawl).

    Combines:
    1. Direct changed test files + colocated `<stem>.test.*`
    2. 2-hop static reverse import graph (handling ESM `.js` -> `.ts` and `@/` aliases, with hub guard)
    3. External workspace package import matches (e.g. `@chat/branding` when `packages/branding/**` changed)
    4. Word-boundary stem token matching (catches HTTP route tests calling app.request)
    5. Optional `always_include` globs
    """
    comp_root = comp_dir.expanduser().resolve()
    all_code_files: list[str] = []
    all_tests: list[str] = []

    for path in sorted(comp_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(comp_root)
        if _should_skip_parts(rel.parts) or ".astro" in rel.parts:
            continue
        if path.suffix.lower() not in JS_SOURCE_EXTENSIONS:
            continue
        rel_posix = rel.as_posix()
        all_code_files.append(rel_posix)
        if _is_js_test_file(rel_posix, exclude_globs=exclude_globs):
            all_tests.append(rel_posix)

    all_tests_set = set(all_tests)
    known_files = set(all_code_files)

    norm_changed = list(dict.fromkeys(str(f).strip().replace("\\", "/").lstrip("./") for f in changed_rel_files if str(f).strip()))
    direct_tests: set[str] = set()
    source_changed: list[str] = []

    for rel in norm_changed:
        if rel in all_tests_set:
            direct_tests.add(rel)
            continue
        source_changed.append(rel)
        p = Path(rel)
        for suf in (".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx", ".test.js", ".test.mjs"):
            cand = (p.parent / f"{p.stem}{suf}").as_posix()
            if cand in all_tests_set:
                direct_tests.add(cand)
            cand_sub = (p.parent / "__tests__" / f"{p.stem}{suf}").as_posix()
            if cand_sub in all_tests_set:
                direct_tests.add(cand_sub)

    always_tests = set(_match_always_include(all_tests, always_include))

    # Build static reverse import graph
    import_graph_tests: set[str] = set()
    ext_pkg_tokens = [t.strip() for t in (external_package_tokens or []) if t.strip()]

    if (source_changed or ext_pkg_tokens) and all_tests:
        direct_test_importers: dict[str, set[str]] = {}
        non_test_importers: dict[str, set[str]] = {}

        for rel_posix in all_code_files:
            try:
                text = (comp_root / rel_posix).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            is_test = rel_posix in all_tests_set
            for spec in _JS_IMPORT_RE.findall(text):
                if is_test and ext_pkg_tokens and any(tok in spec for tok in ext_pkg_tokens):
                    import_graph_tests.add(rel_posix)
                target = _resolve_js_import(rel_posix, spec, known_files)
                if target and target != rel_posix:
                    if is_test:
                        direct_test_importers.setdefault(target, set()).add(rel_posix)
                    else:
                        non_test_importers.setdefault(target, set()).add(rel_posix)

        hub_test_threshold = max(35, int(len(all_tests) * 0.15))

        def _is_js_hub(rel_f: str) -> bool:
            stem_l = Path(rel_f).stem.lower()
            if stem_l in {"index", "app", "server", "main", "setup", "db", "schema", "config", "env"}:
                return len(non_test_importers.get(rel_f, ())) >= 8 or len(direct_test_importers.get(rel_f, ())) >= 15
            if len(direct_test_importers.get(rel_f, ())) >= hub_test_threshold:
                return True
            if len(non_test_importers.get(rel_f, ())) >= 20:
                return True
            return False

        seeds = [f for f in source_changed if f in known_files]
        visited: set[str] = set(seeds)
        queue: deque[tuple[str, int]] = deque((s, 0) for s in seeds)
        eff_depth = max(0, int(max_depth))

        while queue:
            cur, depth = queue.popleft()
            for t_rel in direct_test_importers.get(cur, ()):
                import_graph_tests.add(t_rel)
            if depth >= eff_depth:
                continue
            if _is_js_hub(cur):
                continue
            for imp in non_test_importers.get(cur, ()):
                if imp in visited or _is_js_hub(imp):
                    continue
                visited.add(imp)
                queue.append((imp, depth + 1))

    # Stem / domain fallback matching (catches HTTP route tests)
    stem_tests: set[str] = set()
    if source_changed and all_tests:
        test_tok_map = {t: set(_tokenize(t)) for t in all_tests}
        phrases: list[tuple[str, ...]] = []
        for rel in source_changed:
            if Path(rel).suffix.lower() not in JS_SOURCE_EXTENSIONS:
                continue
            sp, _ = _extract_stem_phrases(rel)
            phrases.extend(sp)
        for phrase in dict.fromkeys(phrases):
            for t_rel, t_toks in test_tok_map.items():
                if all(tok in t_toks for tok in phrase):
                    stem_tests.add(t_rel)

    indirect = sorted((import_graph_tests | stem_tests) - direct_tests - always_tests)
    capped = len(indirect) > max_indirect
    selected = sorted(direct_tests | always_tests | set(indirect[:max_indirect]))

    return {
        "mode": "affected",
        "total_test_files": len(all_tests),
        "selected_count": len(selected),
        "targets": selected,
        "changed_files": norm_changed,
        "reasons": {
            "direct": len(direct_tests),
            "import_graph": len(import_graph_tests),
            "stem_match": len(stem_tests),
            "always_include": len(always_tests),
        },
        "capped": capped,
    }
