"""FastAPI backend + SSE live streams + static React SPA serving."""

from __future__ import annotations

from factory_kit.adapters.herdr import (
    focus_agent,
    herdr_status,
    list_agents,
    read_agent_output,
    report_job_metadata,
    resolve_agent_for_job,
    send_keys,
    send_prompt,
)
from factory_kit.server.app import create_app
from factory_kit.server.schemas import (
    AgentBindBody,
    AgentKeysBody,
    AgentPromptBody,
    CheckNoteBody,
    ProjectAgentPromptBody,
    TrackerLinkBody,
    TrackerModeBody,
    TrackerSyncBody,
)
from factory_kit.server.security import (
    _ALLOWED_LOCAL_HOSTS,
    _enforce_local_mutation,
    _is_local_host,
    _is_local_origin,
    _resolve_web_dist,
)
from factory_kit.server.serializers import (
    _list_job_artifacts,
    _parse_csv_slugs,
    _serialize_job,
    _serialize_tracker_link,
    _try_disk_artifact_path,
    _validate_artifact_rel_path,
)
from factory_kit.server.watchers import ServerContext

__all__ = [
    "_ALLOWED_LOCAL_HOSTS",
    "AgentBindBody",
    "AgentKeysBody",
    "AgentPromptBody",
    "CheckNoteBody",
    "ProjectAgentPromptBody",
    "ServerContext",
    "TrackerLinkBody",
    "TrackerModeBody",
    "TrackerSyncBody",
    "_enforce_local_mutation",
    "_is_local_host",
    "_is_local_origin",
    "_list_job_artifacts",
    "_parse_csv_slugs",
    "_resolve_web_dist",
    "_serialize_job",
    "_serialize_tracker_link",
    "_try_disk_artifact_path",
    "_validate_artifact_rel_path",
    "create_app",
    "focus_agent",
    "herdr_status",
    "list_agents",
    "read_agent_output",
    "report_job_metadata",
    "resolve_agent_for_job",
    "send_keys",
    "send_prompt",
]
