"""Affected Vitest & JS/TS test discovery (vitest related + static reverse imports)."""

from __future__ import annotations

import fnmatch
import re
from collections import deque
from pathlib import Path
from typing import Any

from factory_kit.affected.common import (
    _extract_stem_phrases,
    _match_always_include,
    _should_skip_parts,
    _tokenize,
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

JS_SOURCE_EXTENSIONS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".astro")
_JS_TEST_FILE_RE = re.compile(r"\.(?:test|spec)\.(?:ts|tsx|js|jsx|mjs|cjs|mts|cts)$")
_JS_IMPORT_RE = re.compile(
    r"""(?:from\s+|import\s*\(\s*|require\s*\(\s*|import\s+)['"]([^'"]+)['"]"""
)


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
