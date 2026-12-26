"""Affected .NET / C# test class discovery (`dotnet test --filter`)."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any

from factory_kit.affected.common import STOPWORDS, _singularize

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
