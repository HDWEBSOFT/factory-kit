"""Base classes and managed-block helpers for external ticket tracker adapters."""

from __future__ import annotations

import abc
import re
from dataclasses import dataclass, field
from typing import Any

MANAGED_BEGIN_COMMENT = "<!-- factory-kit:begin -->"
MANAGED_END_COMMENT = "<!-- factory-kit:end -->"
MANAGED_HEADING = "## Factory Kit Sync"
MANAGED_FOOTER_TEXT = "End of factory-kit sync"

_COMMENT_SPAN_RE = re.compile(
    r"(?:^|\n)(?:\\\\[ \t]*\n+)*\\*<!--\s*factory-kit:begin\s*-->.*?\\*<!--\s*factory-kit:end\s*-->",
    re.DOTALL | re.IGNORECASE,
)

# Visible fallback markers that survive rich-text round-trips (e.g. ClickUp Delta -> Markdown)
# when HTML comments are stripped or escaped by the remote tracker.
_VISIBLE_START_RE = re.compile(
    r"(?:^|\n)(?:(?:[-*_][ \t]*){3,}\n+)*#{2,3}\s+Factory Kit Sync\b",
    re.IGNORECASE,
)
_VISIBLE_END_RE = re.compile(
    r"(?:\n(?:[-*_][ \t]*){3,})?\n[ \t]*[*_]*End of factory-kit sync[*_]*[ \t]*(?:\n|$)",
    re.IGNORECASE,
)


class TrackerError(Exception):
    """Structured error raised by tracker adapters."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        code: str = "tracker_error",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retryable = retryable


@dataclass(slots=True)
class TrackerListInfo:
    provider: str
    list_id: str
    name: str
    statuses: list[str] = field(default_factory=list)
    url: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "list_id": self.list_id,
            "name": self.name,
            "statuses": list(self.statuses),
            "url": self.url,
            "extra": dict(self.extra),
        }


@dataclass(slots=True)
class TrackerTask:
    external_id: str
    url: str | None
    name: str
    status: str | None = None
    parent_id: str | None = None
    markdown_description: str = ""
    pm_description: str = ""


@dataclass(slots=True)
class TrackerTaskPayload:
    name: str
    markdown_description: str
    status: str | None = None
    parent_id: str | None = None
    tags: list[str] = field(default_factory=list)


def render_managed_block(body_md: str, *, include_html_comments: bool = True) -> str:
    """Wrap rendered markdown inside visible sentinels and optional HTML comment markers."""
    cleaned = body_md.strip()
    inner = (
        "---\n\n"
        f"{MANAGED_HEADING}\n\n"
        f"{cleaned}\n\n"
        "---\n"
        f"_{MANAGED_FOOTER_TEXT}_"
    )
    if include_html_comments:
        return f"{MANAGED_BEGIN_COMMENT}\n{inner}\n{MANAGED_END_COMMENT}"
    return inner


def strip_managed_block(existing_md: str | None) -> str:
    """Return user/PM-authored markdown with any factory-kit managed block removed."""
    existing = (existing_md or "").replace("\r\n", "\n")
    if not existing.strip():
        return ""
    m_comment = _COMMENT_SPAN_RE.search(existing)
    if m_comment:
        before = existing[: m_comment.start()].rstrip()
        after = existing[m_comment.end() :].lstrip("\n")
        return "\n\n".join(p for p in (before, after) if p).strip()
    m_start = _VISIBLE_START_RE.search(existing)
    if m_start:
        before = existing[: m_start.start()].rstrip()
        m_end = _VISIBLE_END_RE.search(existing, pos=m_start.end())
        after = existing[m_end.end() :].lstrip("\n") if m_end else ""
        return "\n\n".join(p for p in (before, after) if p).strip()
    return existing.strip()


def merge_managed_block(existing_md: str | None, managed_block: str) -> str:
    """Insert or replace the factory-kit managed block while preserving surrounding user content."""
    block = managed_block.strip()
    existing = (existing_md or "").replace("\r\n", "\n")
    if not existing.strip():
        return block + "\n"

    # 1. Exact HTML comment block (Linear, GitHub, pure Markdown)
    m_comment = _COMMENT_SPAN_RE.search(existing)
    if m_comment:
        before = existing[: m_comment.start()].rstrip()
        after = existing[m_comment.end() :].lstrip("\n")
        parts = [p for p in (before, block, after) if p]
        return "\n\n".join(parts).rstrip() + "\n"

    # 2. Visible Markdown sentinel fallback (e.g. ClickUp after stripping HTML comments)
    m_start = _VISIBLE_START_RE.search(existing)
    if m_start:
        start_idx = m_start.start()
        before = existing[:start_idx].rstrip()
        m_end = _VISIBLE_END_RE.search(existing, pos=m_start.end())
        if m_end:
            after = existing[m_end.end() :].lstrip("\n")
        else:
            after = ""
        parts = [p for p in (before, block, after) if p]
        return "\n\n".join(parts).rstrip() + "\n"

    # 3. First sync onto an existing user-authored task: append at the bottom
    return existing.rstrip() + "\n\n" + block + "\n"


class TrackerAdapter(abc.ABC):
    """Provider-neutral contract for ticket management systems."""

    provider: str = "none"
    supports_html_comments: bool = True
    uses_managed_updates: bool = False

    @abc.abstractmethod
    def inspect_target(self) -> TrackerListInfo:
        """Inspect configured destination (list/board/project) and return valid statuses."""

    @abc.abstractmethod
    def get_task(self, external_id: str) -> TrackerTask | None:
        """Fetch an existing remote task including its Markdown description, or None if 404."""

    @abc.abstractmethod
    def create_task(self, payload: TrackerTaskPayload) -> TrackerTask:
        """Create a new top-level task or subtask (when payload.parent_id is set)."""

    @abc.abstractmethod
    def update_task(self, external_id: str, payload: TrackerTaskPayload) -> TrackerTask:
        """Update an existing remote task."""

    def task_url(self, external_id: str) -> str | None:
        return None
