"""Tracker sync package mapping ADRs to parent tasks and slice specs to subtasks."""

from __future__ import annotations

from factory_kit.tracker_sync.engine import (
    _sync_single_entity,
    discover_project_tracker_lists,
    inspect_project_tracker,
    maybe_auto_sync_job,
    sync_project_tracker,
)
from factory_kit.tracker_sync.links import (
    _get_or_init_link,
    _load_repo_links_file,
    _save_repo_link,
    _upsert_link_row,
    _write_job_tracker_to_board,
    get_project_tracker_status,
    link_entity_to_tracker,
    set_project_tracker_mode,
)
from factory_kit.tracker_sync.pull import _slugify_title, parse_tracker_reference, pull_ticket_to_factory
from factory_kit.tracker_sync.render import (
    ResolvedAdr,
    _clean_adr_title,
    _derive_adr_stage,
    _extract_heading,
    _format_checks_md,
    _job_prefix,
    _looks_like_factory_title,
    _map_status,
    _payload_sha,
    _render_adr_parent_body,
    _render_job_body,
    resolve_adr_for_idea,
    resolve_spec_for_job,
)

__all__ = [
    "ResolvedAdr",
    "_clean_adr_title",
    "_derive_adr_stage",
    "_extract_heading",
    "_format_checks_md",
    "_get_or_init_link",
    "_job_prefix",
    "_load_repo_links_file",
    "_looks_like_factory_title",
    "_map_status",
    "_payload_sha",
    "_render_adr_parent_body",
    "_render_job_body",
    "_save_repo_link",
    "_slugify_title",
    "_sync_single_entity",
    "_upsert_link_row",
    "_write_job_tracker_to_board",
    "discover_project_tracker_lists",
    "get_project_tracker_status",
    "inspect_project_tracker",
    "link_entity_to_tracker",
    "maybe_auto_sync_job",
    "parse_tracker_reference",
    "pull_ticket_to_factory",
    "resolve_adr_for_idea",
    "resolve_spec_for_job",
    "set_project_tracker_mode",
    "sync_project_tracker",
]
