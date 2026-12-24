"""Tracker adapter package (ClickUp and future Linear/Jira/Monday adapters)."""

from factory_kit.adapters.tracker.base import (
    MANAGED_BEGIN_COMMENT,
    MANAGED_END_COMMENT,
    MANAGED_FOOTER_TEXT,
    MANAGED_HEADING,
    TrackerAdapter,
    TrackerError,
    TrackerListInfo,
    TrackerTask,
    TrackerTaskPayload,
    merge_managed_block,
    render_managed_block,
)
from factory_kit.adapters.tracker.clickup import ClickUpAdapter
from factory_kit.adapters.tracker.monday import MondayAdapter, markdown_to_monday_html
from factory_kit.adapters.tracker.registry import SUPPORTED_TRACKER_PROVIDERS, build_tracker_adapter

__all__ = [
    "ClickUpAdapter",
    "MondayAdapter",
    "MANAGED_BEGIN_COMMENT",
    "MANAGED_END_COMMENT",
    "MANAGED_FOOTER_TEXT",
    "MANAGED_HEADING",
    "SUPPORTED_TRACKER_PROVIDERS",
    "TrackerAdapter",
    "TrackerError",
    "TrackerListInfo",
    "TrackerTask",
    "TrackerTaskPayload",
    "build_tracker_adapter",
    "markdown_to_monday_html",
    "merge_managed_block",
    "render_managed_block",
]
