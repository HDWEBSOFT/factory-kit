"""ClickUp REST API v2 adapter for factory-kit tracker sync."""

from __future__ import annotations

import time
from typing import Any

import httpx

from factory_kit.adapters.tracker.base import (
    TrackerAdapter,
    TrackerError,
    TrackerListInfo,
    TrackerTask,
    TrackerTaskPayload,
)

DEFAULT_CLICKUP_API_BASE = "https://api.clickup.com/api/v2"
MAX_429_RETRIES = 2


class ClickUpAdapter(TrackerAdapter):
    """ClickUp API v2 client supporting ADR parent tasks and slice subtasks."""

    provider = "clickup"
    supports_html_comments = False

    def __init__(
        self,
        *,
        list_id: str,
        token: str,
        workspace_id: str | None = None,
        base_url: str | None = None,
        timeout: float = 20.0,
        client: httpx.Client | None = None,
        require_list_id: bool = True,
    ) -> None:
        clean_list_id = str(list_id or "").strip()
        if require_list_id and not clean_list_id:
            raise TrackerError("ClickUp tracker.list_id is required", status_code=400, code="missing_list_id")
        clean_token = str(token or "").strip()
        if not clean_token:
            raise TrackerError(
                "ClickUp API token not configured (set CLICKUP_API_TOKEN, tracker.token_file, or ~/.factory-kit/credentials.toml)",
                status_code=401,
                code="missing_token",
            )
        self.list_id = clean_list_id
        self.workspace_id = str(workspace_id or "").strip() or None
        self._token = clean_token
        self.base_url = (base_url or DEFAULT_CLICKUP_API_BASE).rstrip("/")
        self.timeout = timeout
        self._external_client = client

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": self._token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def task_url(self, external_id: str) -> str:
        return f"https://app.clickup.com/t/{external_id}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> dict[str, Any] | None:
        url = f"{self.base_url}{path}"
        attempts = 0
        while True:
            attempts += 1
            try:
                if self._external_client is not None:
                    resp = self._external_client.request(
                        method,
                        url,
                        headers=self._headers(),
                        params=params,
                        json=json_body,
                        timeout=self.timeout,
                    )
                else:
                    with httpx.Client(timeout=self.timeout) as client:
                        resp = client.request(
                            method,
                            url,
                            headers=self._headers(),
                            params=params,
                            json=json_body,
                        )
            except httpx.HTTPError as exc:
                raise TrackerError(
                    f"ClickUp network error on {method} {path}: {exc}",
                    status_code=503,
                    code="clickup_network_error",
                    retryable=True,
                ) from exc

            if resp.status_code == 404 and allow_404:
                return None

            if resp.status_code == 429 and attempts <= MAX_429_RETRIES:
                retry_after_raw = resp.headers.get("Retry-After")
                try:
                    sleep_s = min(5.0, max(0.5, float(retry_after_raw or 1.0)))
                except ValueError:
                    sleep_s = 1.0
                time.sleep(sleep_s)
                continue

            if resp.status_code >= 400:
                err_msg = self._extract_error_message(resp)
                code = "clickup_auth_error" if resp.status_code in (401, 403) else "clickup_api_error"
                raise TrackerError(
                    f"ClickUp API {resp.status_code} on {method} {path}: {err_msg}",
                    status_code=resp.status_code if 400 <= resp.status_code < 600 else 502,
                    code=code,
                    retryable=resp.status_code in (429, 500, 502, 503, 504),
                )

            if not resp.text.strip():
                return {}
            try:
                parsed = resp.json()
            except ValueError as exc:
                raise TrackerError(
                    f"ClickUp API returned non-JSON response on {method} {path}",
                    status_code=502,
                    code="clickup_invalid_json",
                ) from exc
            return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _extract_error_message(resp: httpx.Response) -> str:
        try:
            body = resp.json()
            if isinstance(body, dict):
                err = body.get("err") or body.get("error") or body.get("message")
                ecode = body.get("ECODE")
                if err and ecode:
                    return f"{err} ({ecode})"
                if err:
                    return str(err)
        except ValueError:
            pass
        text = resp.text.strip()
        return text[:200] if text else resp.reason_phrase

    @staticmethod
    def _parse_task(data: dict[str, Any]) -> TrackerTask:
        task_id = str(data.get("id") or "")
        status_obj = data.get("status")
        status_name: str | None = None
        if isinstance(status_obj, dict) and status_obj.get("status"):
            status_name = str(status_obj["status"])
        elif isinstance(status_obj, str):
            status_name = status_obj

        raw_parent = data.get("parent")
        parent_id = str(raw_parent) if raw_parent else None
        md_desc = data.get("markdown_description")
        if md_desc is None:
            md_desc = data.get("description") or data.get("text_content") or ""
        return TrackerTask(
            external_id=task_id,
            url=str(data.get("url") or f"https://app.clickup.com/t/{task_id}"),
            name=str(data.get("name") or ""),
            status=status_name,
            parent_id=parent_id,
            markdown_description=str(md_desc),
        )

    def inspect_target(self) -> TrackerListInfo:
        data = self._request("GET", f"/list/{self.list_id}") or {}
        statuses: list[str] = []
        for st in data.get("statuses") or []:
            if isinstance(st, dict) and st.get("status"):
                statuses.append(str(st["status"]))
        folder_name = data.get("folder", {}).get("name") if isinstance(data.get("folder"), dict) else None
        space_name = data.get("space", {}).get("name") if isinstance(data.get("space"), dict) else None
        return TrackerListInfo(
            provider=self.provider,
            list_id=self.list_id,
            name=str(data.get("name") or self.list_id),
            statuses=statuses,
            extra={
                "folder": folder_name,
                "space": space_name,
                "task_count": data.get("task_count"),
            },
        )

    def get_task(self, external_id: str) -> TrackerTask | None:
        params: dict[str, str] = {"include_markdown_description": "true"}
        if "-" in external_id and self.workspace_id:
            params["custom_task_ids"] = "true"
            params["team_id"] = self.workspace_id
        data = self._request(
            "GET",
            f"/task/{external_id}",
            params=params,
            allow_404=True,
        )
        if data is None:
            return None
        if self.workspace_id and data.get("team_id") and str(data["team_id"]) != self.workspace_id:
            raise TrackerError(
                f"ClickUp task '{external_id}' belongs to workspace '{data['team_id']}', expected '{self.workspace_id}'",
                status_code=403,
                code="workspace_mismatch",
            )
        return self._parse_task(data)

    def discover_lists(self, workspace_id: str | None = None) -> dict[str, Any]:
        """Read-only discovery of ClickUp spaces, folders, and lists for configuration."""
        ws_id = str(workspace_id or self.workspace_id or "").strip()
        workspaces: list[dict[str, Any]] = []
        if not ws_id:
            teams_data = self._request("GET", "/team") or {}
            for team in teams_data.get("teams") or []:
                if isinstance(team, dict) and team.get("id"):
                    workspaces.append({"id": str(team["id"]), "name": str(team.get("name") or "")})
            if len(workspaces) == 1:
                ws_id = workspaces[0]["id"]
            else:
                return {"provider": self.provider, "workspaces": workspaces, "lists": []}

        spaces_data = self._request("GET", f"/team/{ws_id}/space", params={"archived": "false"}) or {}
        discovered: list[dict[str, Any]] = []
        for sp in spaces_data.get("spaces") or []:
            if not isinstance(sp, dict) or not sp.get("id"):
                continue
            sp_id = str(sp["id"])
            sp_name = str(sp.get("name") or sp_id)
            folderless = self._request("GET", f"/space/{sp_id}/list", params={"archived": "false"}) or {}
            for lst in folderless.get("lists") or []:
                if isinstance(lst, dict) and lst.get("id"):
                    discovered.append(
                        {
                            "list_id": str(lst["id"]),
                            "name": str(lst.get("name") or ""),
                            "space": sp_name,
                            "folder": None,
                            "task_count": lst.get("task_count"),
                            "statuses": [
                                str(s["status"]) for s in (lst.get("statuses") or []) if isinstance(s, dict) and s.get("status")
                            ],
                        }
                    )
            folders_data = self._request("GET", f"/space/{sp_id}/folder", params={"archived": "false"}) or {}
            for fld in folders_data.get("folders") or []:
                if not isinstance(fld, dict):
                    continue
                fld_name = str(fld.get("name") or "")
                for lst in fld.get("lists") or []:
                    if isinstance(lst, dict) and lst.get("id"):
                        discovered.append(
                            {
                                "list_id": str(lst["id"]),
                                "name": str(lst.get("name") or ""),
                                "space": sp_name,
                                "folder": fld_name,
                                "task_count": lst.get("task_count"),
                                "statuses": [
                                    str(s["status"])
                                    for s in (lst.get("statuses") or [])
                                    if isinstance(s, dict) and s.get("status")
                                ],
                            }
                        )
        return {"provider": self.provider, "workspace_id": ws_id, "lists": discovered}

    def create_task(self, payload: TrackerTaskPayload) -> TrackerTask:
        body: dict[str, Any] = {
            "name": payload.name,
            "markdown_description": payload.markdown_description,
        }
        if payload.status:
            body["status"] = payload.status
        if payload.parent_id:
            body["parent"] = payload.parent_id
        if payload.tags:
            body["tags"] = [str(t).strip() for t in payload.tags if str(t).strip()]
        data = self._request("POST", f"/list/{self.list_id}/task", json_body=body) or {}
        return self._parse_task(data)

    def update_task(self, external_id: str, payload: TrackerTaskPayload) -> TrackerTask:
        body: dict[str, Any] = {
            "name": payload.name,
            "markdown_description": payload.markdown_description,
        }
        if payload.status:
            body["status"] = payload.status
        if payload.parent_id:
            body["parent"] = payload.parent_id
        data = self._request("PUT", f"/task/{external_id}", json_body=body) or {}
        return self._parse_task(data)
