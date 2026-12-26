"""Affected test discovery for fast per-task verification (Python AST/stem, JS/TS, .NET)."""

from __future__ import annotations

from factory_kit.affected.common import (
    GENERIC_SUFFIXES,
    SKIP_DIRS,
    STOPWORDS,
    _extract_stem_phrases,
    _match_always_include,
    _should_skip_parts,
    _singularize,
    _tokenize,
)
from factory_kit.affected.dotnet import (
    DOTNET_GENERIC_IDENTIFIERS,
    DOTNET_SKIP_DIRS,
    _cs_is_skipped,
    _dotnet_stem_tokens,
    _extract_cs_declared_types,
    _extract_cs_test_classes,
    _pascal_from_stem,
    discover_affected_dotnet_tests,
)
from factory_kit.affected.js import (
    JS_SOURCE_EXTENSIONS,
    VITEST_CONFIG_BASENAMES,
    VITEST_RELATED_EXTENSIONS,
    _is_js_test_file,
    _resolve_js_import,
    discover_affected_js_tests,
    discover_affected_vitest_targets,
)
from factory_kit.affected.python import (
    PY_HUB_LEAF_NAMES,
    PY_HUB_MODULES,
    _extract_imported_modules,
    _is_pytest_file,
    _list_pytest_files,
    _path_to_module,
    discover_affected_pytest_targets,
)

__all__ = [
    "DOTNET_GENERIC_IDENTIFIERS",
    "DOTNET_SKIP_DIRS",
    "GENERIC_SUFFIXES",
    "JS_SOURCE_EXTENSIONS",
    "PY_HUB_LEAF_NAMES",
    "PY_HUB_MODULES",
    "SKIP_DIRS",
    "STOPWORDS",
    "VITEST_CONFIG_BASENAMES",
    "VITEST_RELATED_EXTENSIONS",
    "_cs_is_skipped",
    "_dotnet_stem_tokens",
    "_extract_cs_declared_types",
    "_extract_cs_test_classes",
    "_extract_imported_modules",
    "_extract_stem_phrases",
    "_is_js_test_file",
    "_is_pytest_file",
    "_list_pytest_files",
    "_match_always_include",
    "_pascal_from_stem",
    "_path_to_module",
    "_resolve_js_import",
    "_should_skip_parts",
    "_singularize",
    "_tokenize",
    "discover_affected_dotnet_tests",
    "discover_affected_js_tests",
    "discover_affected_pytest_targets",
    "discover_affected_vitest_targets",
]
