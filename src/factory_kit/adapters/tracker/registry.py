"""Registry resolving tracker provider names to concrete TrackerAdapter instances."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from factory_kit.adapters.tracker.base import TrackerAdapter, TrackerError
from factory_kit.adapters.tracker.clickup import ClickUpAdapter
from factory_kit.adapters.tracker.monday import MondayAdapter
from factory_kit.config import resolve_tracker_token

SUPPORTED_TRACKER_PROVIDERS = ("clickup", "monday")


def build_tracker_adapter(
    tracker_cfg: dict[str, Any],
    *,
    project_slug: str | None = None,
    repo_root: Path | None = None,
    token_override: str | None = None,
    http_client: httpx.Client | None = None,
    require_list_id: bool = True,
) -> TrackerAdapter:
    provider = str(tracker_cfg.get("provider") or "none").strip().lower()
    if not provider or provider == "none":
        raise TrackerError(
            "No tracker provider configured in factory/config.json (set tracker.provider)",
            status_code=400,
            code="tracker_not_configured",
        )
    token = (
        token_override
        if token_override is not None
        else (resolve_tracker_token(tracker_cfg, project_slug, repo_root=repo_root) or "")
    )
    if provider == "clickup":
        return ClickUpAdapter(
            list_id=str(tracker_cfg.get("list_id") or ""),
            token=token,
            workspace_id=str(tracker_cfg.get("workspace_id") or "") or None,
            base_url=str(tracker_cfg.get("api_base_url") or "") or None,
            client=http_client,
            require_list_id=require_list_id,
        )
    if provider == "monday":
        board_id = str(tracker_cfg.get("board_id") or tracker_cfg.get("list_id") or "")
        return MondayAdapter(
            board_id=board_id,
            token=token,
            group_id=str(tracker_cfg.get("group_id") or "") or None,
            status_column_id=str(tracker_cfg.get("status_column_id") or "") or None,
            subitem_status_column_id=str(tracker_cfg.get("subitem_status_column_id") or "") or None,
            base_url=str(tracker_cfg.get("api_base_url") or "") or None,
            client=http_client,
            require_board_id=require_list_id,
        )
    raise TrackerError(
        f"Unsupported tracker provider '{provider}'. Supported: {', '.join(SUPPORTED_TRACKER_PROVIDERS)}",
        status_code=400,
        code="unsupported_provider",
    )
