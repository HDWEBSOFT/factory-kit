"""Stack-agnostic deterministic verification adapters (re-export facade)."""

from __future__ import annotations

from factory_kit.adapters.verify.dotnet import _render_dotnet_verify_md, run_dotnet_verify
from factory_kit.adapters.verify.generic import run_generic_verify
from factory_kit.adapters.verify.node_ts import run_node_ts_verify
from factory_kit.adapters.verify.parsers import parse_pytest_results, parse_trx_results, parse_vitest_json
from factory_kit.adapters.verify.python_ts import (
    _build_pytest_cmd,
    _build_vitest_cmd,
    _build_vitest_related_cmd,
    _detect_py_ts_components,
    _render_python_ts_verify_md,
    run_python_ts_verify,
)
from factory_kit.adapters.verify.runner import (
    FRONTEND_LOCKFILES,
    CmdResult,
    _copy_env_file_if_missing,
    _files_identical,
    _inject_vitest_workers,
    _lockfiles_match,
    _prepare_frontend_node_modules,
    _resolve_capped_workers,
    _resolve_component_always_include,
    _resolve_component_scope,
    _verify_pid_guard,
    run_cmd,
    terminate_stale_verify,
)

__all__ = [
    "CmdResult",
    "FRONTEND_LOCKFILES",
    "_build_pytest_cmd",
    "_build_vitest_cmd",
    "_build_vitest_related_cmd",
    "_copy_env_file_if_missing",
    "_detect_py_ts_components",
    "_files_identical",
    "_inject_vitest_workers",
    "_lockfiles_match",
    "_prepare_frontend_node_modules",
    "_render_dotnet_verify_md",
    "_render_python_ts_verify_md",
    "_resolve_capped_workers",
    "_resolve_component_always_include",
    "_resolve_component_scope",
    "_verify_pid_guard",
    "parse_pytest_results",
    "parse_trx_results",
    "parse_vitest_json",
    "run_cmd",
    "run_dotnet_verify",
    "run_generic_verify",
    "run_node_ts_verify",
    "run_python_ts_verify",
    "terminate_stale_verify",
]
