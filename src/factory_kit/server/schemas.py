"""Pydantic request schemas for Factory Kit dashboard API."""

from __future__ import annotations

from pydantic import BaseModel


class CheckNoteBody(BaseModel):
    note: str | None = None


class AgentBindBody(BaseModel):
    pane_id: str | None = None


class AgentPromptBody(BaseModel):
    text: str
    force: bool = False


class ProjectAgentPromptBody(BaseModel):
    pane_id: str
    text: str
    force: bool = False


class AgentKeysBody(BaseModel):
    keys: list[str]


class TrackerSyncBody(BaseModel):
    job_id: str | None = None
    active_only: bool = False
    dry_run: bool = False
    force: bool = False
    recreate: bool = False


class TrackerLinkBody(BaseModel):
    external_id: str
    url: str | None = None
    parent_external_id: str | None = None


class TrackerModeBody(BaseModel):
    sync_mode: str
