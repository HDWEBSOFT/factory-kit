"""Multi-runtime role routing and Herdr (`hc`) worker dispatch package."""

from __future__ import annotations

from factory_kit.dispatch.brief import (
    _load_role_instructions,
    _stage_remote_job_context,
    _strip_frontmatter,
    render_dispatch_brief,
)
from factory_kit.dispatch.routing import (
    REVIEW_ROLES,
    ROLE_ALIASES,
    ROLE_TEMPLATES,
    VALID_ROLES,
    _file_sha256,
    _find_local_binary,
    _git_head_sha,
    _store_for_root,
    _sync_db_best_effort,
    normalize_role,
    parse_route_overrides,
    plan_route,
    read_job_route_file,
    target_output_path,
    validate_role_output,
    write_job_route_file,
)
from factory_kit.dispatch.runner import _record_dispatch_history, _save_terminal_log, dispatch_role
from factory_kit.dispatch.slots import (
    _mutate_slots_state,
    _pid_alive,
    _read_slots_state_unlocked,
    acquire_dispatch_slot,
    get_dispatch_queue_state,
    get_dispatch_slots_dir,
)

__all__ = [
    "REVIEW_ROLES",
    "ROLE_ALIASES",
    "ROLE_TEMPLATES",
    "VALID_ROLES",
    "_file_sha256",
    "_find_local_binary",
    "_git_head_sha",
    "_load_role_instructions",
    "_mutate_slots_state",
    "_pid_alive",
    "_read_slots_state_unlocked",
    "_record_dispatch_history",
    "_save_terminal_log",
    "_stage_remote_job_context",
    "_store_for_root",
    "_strip_frontmatter",
    "_sync_db_best_effort",
    "acquire_dispatch_slot",
    "dispatch_role",
    "get_dispatch_queue_state",
    "get_dispatch_slots_dir",
    "normalize_role",
    "parse_route_overrides",
    "plan_route",
    "read_job_route_file",
    "render_dispatch_brief",
    "target_output_path",
    "validate_role_output",
    "write_job_route_file",
]
