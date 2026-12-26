"""Affected pytest test discovery via Python AST reverse imports and stem matching."""

from __future__ import annotations

import ast
from collections import deque
from pathlib import Path
from typing import Any

from factory_kit.affected.common import (
    _extract_stem_phrases,
    _match_always_include,
    _should_skip_parts,
    _tokenize,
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
