"""monday.com GraphQL API v2 adapter for factory-kit tracker sync."""

from __future__ import annotations

import html
import json
import re
import time
from typing import Any

import httpx

from factory_kit.adapters.tracker.base import (
    MANAGED_FOOTER_TEXT,
    MANAGED_HEADING,
    TrackerAdapter,
    TrackerError,
    TrackerListInfo,
    TrackerTask,
    TrackerTaskPayload,
)

DEFAULT_MONDAY_API_URL = "https://api.monday.com/v2"
MONDAY_API_VERSION = "2024-10"
MAX_429_RETRIES = 2
MAX_ITEM_NAME_LEN = 255

_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_RE = re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)")
_BARE_URL_RE = re.compile(r"(?<!href=\")(?<!>)(https?://[^\s<]+)")


def _truncate_item_name(name: str) -> str:
    clean = " ".join((name or "").split()).strip()
    if len(clean) <= MAX_ITEM_NAME_LEN:
        return clean or "Untitled"
    return clean[: MAX_ITEM_NAME_LEN - 1].rstrip() + "…"


def _format_inline_html(text: str) -> str:
    placeholders: list[str] = []

    def _stash(raw_html: str) -> str:
        idx = len(placeholders)
        placeholders.append(raw_html)
        return f"\x00PH{idx}\x00"

    escaped = html.escape(text, quote=False)
    escaped = _INLINE_CODE_RE.sub(lambda m: _stash(f"<code>{m.group(1)}</code>"), escaped)
    escaped = _LINK_RE.sub(
        lambda m: _stash(f'<a href="{html.escape(m.group(2), quote=True)}" target="_blank">{m.group(1)}</a>'),
        escaped,
    )
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _ITALIC_RE.sub(r"<em>\1</em>", escaped)
    escaped = _BARE_URL_RE.sub(
        lambda m: _stash(f'<a href="{html.escape(m.group(1), quote=True)}" target="_blank">{m.group(1)}</a>'),
        escaped,
    )
    for idx, val in enumerate(placeholders):
        escaped = escaped.replace(f"\x00PH{idx}\x00", val)
    return escaped


def markdown_to_monday_html(md: str) -> str:
    """Convert factory-kit Markdown (headings, tables, checklists, code fences) to clean Monday Update HTML."""
    lines = (md or "").replace("\r\n", "\n").splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        raw = lines[i]
        stripped = raw.strip()

        if not stripped:
            i += 1
            continue

        # Strip HTML comment markers if present
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            i += 1
            continue

        # Horizontal rule
        if re.fullmatch(r"[-*_]{3,}", stripped) or stripped == "* * *":
            out.append("<hr/>")
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            code_html = html.escape("\n".join(code_lines))
            out.append(f"<pre><code>{code_html}</code></pre>")
            continue

        # Headings
        m_head = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if m_head:
            lvl = min(4, max(2, len(m_head.group(1))))
            out.append(f"<h{lvl}>{_format_inline_html(m_head.group(2).strip())}</h{lvl}>")
            i += 1
            continue

        # Markdown table
        if stripped.startswith("|") and i + 1 < n and re.match(r"^\|[\s:|-]+\|?$", lines[i + 1].strip()):
            header_cells = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            body_rows: list[list[str]] = []
            while i < n and lines[i].strip().startswith("|"):
                row_cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                body_rows.append(row_cells)
                i += 1
            th_html = "".join(f"<th>{_format_inline_html(c)}</th>" for c in header_cells)
            tr_html = "".join(
                "<tr>" + "".join(f"<td>{_format_inline_html(c)}</td>" for c in r) + "</tr>" for r in body_rows
            )
            out.append(f"<table><thead><tr>{th_html}</tr></thead><tbody>{tr_html}</tbody></table>")
            continue

        # Bullet / checklist list
        if re.match(r"^[-*]\s+", stripped):
            items_html: list[str] = []
            while i < n and re.match(r"^\s*[-*]\s+", lines[i]):
                item_txt = re.sub(r"^\s*[-*]\s+", "", lines[i]).strip()
                m_chk = re.match(r"^\[([ xX])\]\s*(.*)$", item_txt)
                if m_chk:
                    icon = "☑" if m_chk.group(1).lower() == "x" else "☐"
                    items_html.append(f"<li>{icon} {_format_inline_html(m_chk.group(2))}</li>")
                else:
                    items_html.append(f"<li>{_format_inline_html(item_txt)}</li>")
                i += 1
            out.append("<ul>" + "".join(items_html) + "</ul>")
            continue

        # Paragraph
        para_lines: list[str] = [stripped]
        i += 1
        while i < n:
            nxt = lines[i].strip()
            if (
                not nxt
                or nxt.startswith("#")
                or nxt.startswith("```")
                or nxt.startswith("|")
                or nxt.startswith("<!--")
                or re.match(r"^[-*]\s+", nxt)
                or re.fullmatch(r"[-*_]{3,}", nxt)
            ):
                break
            para_lines.append(nxt)
            i += 1
        out.append("<p>" + "<br/>".join(_format_inline_html(p) for p in para_lines) + "</p>")

    return "\n".join(out)


def _extract_status_labels(columns: list[dict[str, Any]], preferred_col_id: str | None = None) -> tuple[str | None, list[str]]:
    status_cols = [c for c in columns if isinstance(c, dict) and str(c.get("type") or "").lower() == "status"]
    if not status_cols:
        return None, []
    chosen = status_cols[0]
    if preferred_col_id:
        for col in status_cols:
            if str(col.get("id") or "") == preferred_col_id:
                chosen = col
                break
    col_id = str(chosen.get("id") or "") or None
    labels: list[str] = []
    raw_settings = chosen.get("settings_str")
    if isinstance(raw_settings, str) and raw_settings.strip():
        try:
            settings = json.loads(raw_settings)
            raw_labels = settings.get("labels") if isinstance(settings, dict) else None
            if isinstance(raw_labels, dict):
                labels = [str(v).strip() for v in raw_labels.values() if str(v).strip()]
        except ValueError:
            pass
    return col_id, labels


def _extract_subitems_board_id(columns: list[dict[str, Any]]) -> str | None:
    for col in columns:
        if not isinstance(col, dict):
            continue
        if str(col.get("type") or "").lower() != "subtasks":
            continue
        raw_settings = col.get("settings_str")
        if isinstance(raw_settings, str) and raw_settings.strip():
            try:
                settings = json.loads(raw_settings)
                board_ids = settings.get("boardIds") if isinstance(settings, dict) else None
                if isinstance(board_ids, list) and board_ids:
                    return str(board_ids[0])
            except ValueError:
                pass
    return None


def _is_managed_update(body: str) -> bool:
    low = (body or "").lower()
    heading = MANAGED_HEADING.lstrip("#").strip().lower()
    footer = MANAGED_FOOTER_TEXT.lower()
    return (heading in low and footer in low) or ("factory-kit:begin" in low)


class MondayAdapter(TrackerAdapter):
    """monday.com GraphQL API v2 client mapping ADRs to items and slices to subitems."""

    provider = "monday"
    supports_html_comments = False
    uses_managed_updates = True

    def __init__(
        self,
        *,
        board_id: str,
        token: str,
        group_id: str | None = None,
        status_column_id: str | None = None,
        subitem_status_column_id: str | None = None,
        base_url: str | None = None,
        timeout: float = 20.0,
        client: httpx.Client | None = None,
        require_board_id: bool = True,
    ) -> None:
        clean_board_id = str(board_id or "").strip()
        if require_board_id and not clean_board_id:
            raise TrackerError(
                "monday.com tracker.board_id (or tracker.list_id) is required",
                status_code=400,
                code="missing_board_id",
            )
        clean_token = str(token or "").strip()
        if not clean_token:
            raise TrackerError(
                "monday.com API token not configured (set MONDAY_API_TOKEN, tracker.token_file, or ~/.factory-kit/credentials.toml)",
                status_code=401,
                code="missing_token",
            )
        self.board_id = clean_board_id
        self.group_id = str(group_id or "").strip() or None
        self.status_column_id = str(status_column_id or "").strip() or None
        self.subitem_status_column_id = str(subitem_status_column_id or "").strip() or None
        self._token = clean_token
        self.api_url = (base_url or DEFAULT_MONDAY_API_URL).rstrip("/")
        self.timeout = timeout
        self._external_client = client
        self._status_col_cache: dict[str, str | None] = {}
        self._subitems_board_id_cache: str | None = None

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": self._token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "API-Version": MONDAY_API_VERSION,
        }

    def _graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables

        attempts = 0
        while True:
            attempts += 1
            try:
                if self._external_client is not None:
                    resp = self._external_client.post(
                        self.api_url,
                        headers=self._headers(),
                        json=payload,
                        timeout=self.timeout,
                    )
                else:
                    with httpx.Client(timeout=self.timeout) as client:
                        resp = client.post(
                            self.api_url,
                            headers=self._headers(),
                            json=payload,
                        )
            except httpx.HTTPError as exc:
                raise TrackerError(
                    f"monday.com network error: {exc}",
                    status_code=503,
                    code="monday_network_error",
                    retryable=True,
                ) from exc

            if resp.status_code == 429 and attempts <= MAX_429_RETRIES:
                retry_after_raw = resp.headers.get("Retry-After")
                try:
                    sleep_s = min(5.0, max(0.5, float(retry_after_raw or 1.0)))
                except ValueError:
                    sleep_s = 1.0
                time.sleep(sleep_s)
                continue

            if resp.status_code >= 400:
                code = "monday_auth_error" if resp.status_code in (401, 403) else "monday_http_error"
                snippet = resp.text.strip()[:200] or resp.reason_phrase
                raise TrackerError(
                    f"monday.com API HTTP {resp.status_code}: {snippet}",
                    status_code=resp.status_code if 400 <= resp.status_code < 600 else 502,
                    code=code,
                    retryable=resp.status_code in (429, 500, 502, 503, 504),
                )

            try:
                body = resp.json()
            except ValueError as exc:
                raise TrackerError(
                    "monday.com API returned non-JSON response",
                    status_code=502,
                    code="monday_invalid_json",
                ) from exc

            if not isinstance(body, dict):
                raise TrackerError("monday.com API returned unexpected payload", status_code=502, code="monday_invalid_json")

            errors = body.get("errors")
            if isinstance(errors, list) and errors:
                first = errors[0]
                msg = str(first.get("message") if isinstance(first, dict) else first)
                err_code = str((first.get("extensions") or {}).get("code") or "monday_graphql_error") if isinstance(first, dict) else "monday_graphql_error"
                is_rate = "COMPLEXITY" in err_code.upper() or "RATE" in err_code.upper()
                if is_rate and attempts <= MAX_429_RETRIES:
                    time.sleep(1.0)
                    continue
                raise TrackerError(
                    f"monday.com GraphQL error: {msg}",
                    status_code=429 if is_rate else 400,
                    code=err_code.lower(),
                    retryable=is_rate,
                )

            data = body.get("data")
            return data if isinstance(data, dict) else {}

    def _fetch_board_columns(self, board_id: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        data = self._graphql(
            """
            query ($boardIds: [ID!]) {
              boards(ids: $boardIds) {
                id
                name
                url
                groups { id title }
                columns { id title type settings_str }
              }
            }
            """,
            {"boardIds": [board_id]},
        )
        boards = data.get("boards") or []
        if not boards or not isinstance(boards[0], dict):
            return None, []
        board = boards[0]
        cols = [c for c in (board.get("columns") or []) if isinstance(c, dict)]
        return board, cols

    def _resolve_status_column_id(self, board_id: str, *, is_subitem: bool = False) -> str | None:
        preferred = self.subitem_status_column_id if is_subitem else self.status_column_id
        if preferred:
            return preferred
        if board_id in self._status_col_cache:
            return self._status_col_cache[board_id]
        _, cols = self._fetch_board_columns(board_id)
        col_id, _ = _extract_status_labels(cols, preferred_col_id=preferred)
        self._status_col_cache[board_id] = col_id
        return col_id

    def _resolve_subitems_board_id(self) -> str | None:
        if self._subitems_board_id_cache:
            return self._subitems_board_id_cache
        if not self.board_id:
            return None
        _, cols = self._fetch_board_columns(self.board_id)
        sub_bid = _extract_subitems_board_id(cols)
        self._subitems_board_id_cache = sub_bid
        return sub_bid

    def inspect_target(self) -> TrackerListInfo:
        board, cols = self._fetch_board_columns(self.board_id)
        if board is None:
            raise TrackerError(
                f"monday.com board '{self.board_id}' not found or inaccessible",
                status_code=404,
                code="board_not_found",
            )
        col_id, statuses = _extract_status_labels(cols, preferred_col_id=self.status_column_id)
        self._status_col_cache[self.board_id] = col_id
        sub_bid = _extract_subitems_board_id(cols)
        self._subitems_board_id_cache = sub_bid
        groups = [
            {"id": str(g["id"]), "title": str(g.get("title") or "")}
            for g in (board.get("groups") or [])
            if isinstance(g, dict) and g.get("id")
        ]
        extra: dict[str, Any] = {
            "board_id": self.board_id,
            "status_column_id": col_id,
            "groups": groups,
        }
        if sub_bid:
            extra["subitems_board_id"] = sub_bid
            _, sub_cols = self._fetch_board_columns(sub_bid)
            sub_col_id, sub_statuses = _extract_status_labels(sub_cols, preferred_col_id=self.subitem_status_column_id)
            self._status_col_cache[sub_bid] = sub_col_id
            extra["subitem_status_column_id"] = sub_col_id
            extra["subitem_statuses"] = sub_statuses
        return TrackerListInfo(
            provider=self.provider,
            list_id=self.board_id,
            name=str(board.get("name") or self.board_id),
            statuses=statuses,
            url=str(board.get("url")) if board.get("url") else None,
            extra=extra,
        )

    def discover_lists(self, workspace_id: str | None = None) -> dict[str, Any]:
        """Read-only discovery of active Monday boards, groups, and status labels."""
        data = self._graphql(
            """
            query {
              boards(limit: 50, state: active) {
                id
                name
                board_kind
                url
                workspace { id name }
                groups { id title }
                columns { id title type settings_str }
              }
            }
            """
        )
        ws_filter = str(workspace_id or "").strip()
        discovered: list[dict[str, Any]] = []
        for b in data.get("boards") or []:
            if not isinstance(b, dict) or not b.get("id"):
                continue
            name = str(b.get("name") or "")
            if name.startswith("Subitems of "):
                continue
            ws = b.get("workspace") if isinstance(b.get("workspace"), dict) else {}
            ws_id = str(ws.get("id") or "")
            if ws_filter and ws_id and ws_id != ws_filter:
                continue
            cols = [c for c in (b.get("columns") or []) if isinstance(c, dict)]
            col_id, statuses = _extract_status_labels(cols)
            groups = [
                {"id": str(g["id"]), "title": str(g.get("title") or "")}
                for g in (b.get("groups") or [])
                if isinstance(g, dict) and g.get("id")
            ]
            discovered.append(
                {
                    "board_id": str(b["id"]),
                    "list_id": str(b["id"]),
                    "name": name,
                    "workspace": ws.get("name") or None,
                    "workspace_id": ws_id or None,
                    "status_column_id": col_id,
                    "statuses": statuses,
                    "groups": groups,
                    "url": b.get("url"),
                }
            )
        return {"provider": self.provider, "boards": discovered, "lists": discovered}

    def _fetch_item_raw(self, external_id: str) -> dict[str, Any] | None:
        data = self._graphql(
            """
            query ($ids: [ID!]) {
              items(ids: $ids) {
                id
                name
                url
                board { id }
                parent_item { id }
                column_values { id text type }
                updates(limit: 25) { id body text_body }
              }
            }
            """,
            {"ids": [external_id]},
        )
        items = data.get("items") or []
        if not items or not isinstance(items[0], dict):
            return None
        return items[0]

    def get_task(self, external_id: str) -> TrackerTask | None:
        item = self._fetch_item_raw(external_id)
        if item is None:
            return None
        status_text: str | None = None
        for cv in item.get("column_values") or []:
            if isinstance(cv, dict) and str(cv.get("type") or "").lower() == "status" and cv.get("text"):
                status_text = str(cv["text"])
                break
        parent = item.get("parent_item") if isinstance(item.get("parent_item"), dict) else None
        parent_id = str(parent["id"]) if parent and parent.get("id") else None
        managed_body = ""
        pm_updates: list[str] = []
        for upd in item.get("updates") or []:
            if not isinstance(upd, dict):
                continue
            body_html = str(upd.get("body") or "")
            if _is_managed_update(body_html):
                if not managed_body:
                    managed_body = body_html
                continue
            plain = str(upd.get("text_body") or "").strip()
            if not plain and body_html.strip():
                plain = html.unescape(re.sub(r"<[^>]+>", " ", body_html))
                plain = re.sub(r"[ \t]+", " ", plain).strip()
            if plain:
                pm_updates.append(plain)
        # Monday returns newest updates first; reverse so intake reads chronologically
        pm_updates.reverse()
        return TrackerTask(
            external_id=str(item["id"]),
            url=str(item.get("url")) if item.get("url") else None,
            name=str(item.get("name") or ""),
            status=status_text,
            parent_id=parent_id,
            markdown_description=managed_body,
            pm_description="\n\n---\n\n".join(pm_updates),
        )

    def _upsert_managed_update(self, item_id: str, html_body: str, existing_updates: list[dict[str, Any]] | None = None) -> None:
        existing_update_id: str | None = None
        for upd in existing_updates or []:
            if isinstance(upd, dict) and upd.get("id") and _is_managed_update(str(upd.get("body") or "")):
                existing_update_id = str(upd["id"])
                break

        if existing_update_id:
            try:
                self._graphql(
                    """
                    mutation ($updateId: ID!, $body: String!) {
                      edit_update(id: $updateId, body: $body) { id }
                    }
                    """,
                    {"updateId": existing_update_id, "body": html_body},
                )
                return
            except TrackerError:
                # Fallback to posting a new update if edit_update is unavailable for this token/plan
                pass

        self._graphql(
            """
            mutation ($itemId: ID!, $body: String!) {
              create_update(item_id: $itemId, body: $body) { id }
            }
            """,
            {"itemId": item_id, "body": html_body},
        )

    def create_task(self, payload: TrackerTaskPayload) -> TrackerTask:
        item_name = _truncate_item_name(payload.name)
        is_subitem = bool(payload.parent_id)
        col_values: dict[str, Any] = {}

        if payload.status:
            if is_subitem:
                sub_bid = self._resolve_subitems_board_id()
                status_col = self.subitem_status_column_id or (
                    self._resolve_status_column_id(sub_bid, is_subitem=True) if sub_bid else None
                )
            else:
                status_col = self._resolve_status_column_id(self.board_id, is_subitem=False)
            if status_col:
                col_values[status_col] = {"label": payload.status}

        col_values_json = json.dumps(col_values) if col_values else None

        if is_subitem:
            variables: dict[str, Any] = {
                "parentItemId": str(payload.parent_id),
                "itemName": item_name,
            }
            if col_values_json:
                variables["columnValues"] = col_values_json
                query = """
                mutation ($parentItemId: ID!, $itemName: String!, $columnValues: JSON) {
                  create_subitem(parent_item_id: $parentItemId, item_name: $itemName, column_values: $columnValues) {
                    id
                    name
                    url
                    board { id }
                    parent_item { id }
                  }
                }
                """
            else:
                query = """
                mutation ($parentItemId: ID!, $itemName: String!) {
                  create_subitem(parent_item_id: $parentItemId, item_name: $itemName) {
                    id
                    name
                    url
                    board { id }
                    parent_item { id }
                  }
                }
                """
            data = self._graphql(query, variables)
            created = data.get("create_subitem") or {}
        else:
            variables = {
                "boardId": self.board_id,
                "itemName": item_name,
            }
            arg_defs = ["$boardId: ID!", "$itemName: String!"]
            arg_pass = ["board_id: $boardId", "item_name: $itemName"]
            if self.group_id:
                variables["groupId"] = self.group_id
                arg_defs.append("$groupId: String")
                arg_pass.append("group_id: $groupId")
            if col_values_json:
                variables["columnValues"] = col_values_json
                arg_defs.append("$columnValues: JSON")
                arg_pass.append("column_values: $columnValues")
            query = f"""
            mutation ({", ".join(arg_defs)}) {{
              create_item({", ".join(arg_pass)}) {{
                id
                name
                url
                board {{ id }}
              }}
            }}
            """
            data = self._graphql(query, variables)
            created = data.get("create_item") or {}

        item_id = str(created.get("id") or "")
        if not item_id:
            raise TrackerError("monday.com did not return a created item ID", status_code=502, code="monday_create_failed")

        # If subitem status couldn't be set before knowing the hidden subitem board, apply it now
        if is_subitem and payload.status and not col_values:
            sub_board = created.get("board") if isinstance(created.get("board"), dict) else {}
            sub_bid = str(sub_board.get("id") or "")
            if sub_bid:
                self._subitems_board_id_cache = sub_bid
                status_col = self._resolve_status_column_id(sub_bid, is_subitem=True)
                if status_col:
                    self._graphql(
                        """
                        mutation ($boardId: ID!, $itemId: ID!, $columnId: String!, $value: JSON!) {
                          change_column_value(board_id: $boardId, item_id: $itemId, column_id: $columnId, value: $value) {
                            id
                          }
                        }
                        """,
                        {
                            "boardId": sub_bid,
                            "itemId": item_id,
                            "columnId": status_col,
                            "value": json.dumps({"label": payload.status}),
                        },
                    )

        html_body = markdown_to_monday_html(payload.markdown_description)
        if html_body.strip():
            self._upsert_managed_update(item_id, html_body)

        return TrackerTask(
            external_id=item_id,
            url=str(created.get("url")) if created.get("url") else None,
            name=str(created.get("name") or item_name),
            status=payload.status,
            parent_id=str(payload.parent_id) if payload.parent_id else None,
            markdown_description=html_body,
        )

    def update_task(self, external_id: str, payload: TrackerTaskPayload) -> TrackerTask:
        item = self._fetch_item_raw(external_id)
        if item is None:
            raise TrackerError(
                f"monday.com item '{external_id}' not found",
                status_code=404,
                code="remote_task_not_found",
            )

        board_obj = item.get("board") if isinstance(item.get("board"), dict) else {}
        item_board_id = str(board_obj.get("id") or self.board_id)
        parent_obj = item.get("parent_item") if isinstance(item.get("parent_item"), dict) else None
        is_subitem = bool((parent_obj and parent_obj.get("id")) or payload.parent_id)

        item_name = _truncate_item_name(payload.name)
        if item_board_id and item_name != str(item.get("name") or ""):
            self._graphql(
                """
                mutation ($boardId: ID!, $itemId: ID!, $value: String!) {
                  change_simple_column_value(board_id: $boardId, item_id: $itemId, column_id: "name", value: $value) {
                    id
                    name
                  }
                }
                """,
                {"boardId": item_board_id, "itemId": external_id, "value": item_name},
            )

        if payload.status and item_board_id:
            status_col = self._resolve_status_column_id(item_board_id, is_subitem=is_subitem)
            if status_col:
                self._graphql(
                    """
                    mutation ($boardId: ID!, $itemId: ID!, $columnId: String!, $value: JSON!) {
                      change_column_value(board_id: $boardId, item_id: $itemId, column_id: $columnId, value: $value) {
                        id
                      }
                    }
                    """,
                    {
                        "boardId": item_board_id,
                        "itemId": external_id,
                        "columnId": status_col,
                        "value": json.dumps({"label": payload.status}),
                    },
                )

        html_body = markdown_to_monday_html(payload.markdown_description)
        if html_body.strip():
            existing_updates = [u for u in (item.get("updates") or []) if isinstance(u, dict)]
            self._upsert_managed_update(external_id, html_body, existing_updates=existing_updates)

        return TrackerTask(
            external_id=external_id,
            url=str(item.get("url")) if item.get("url") else None,
            name=item_name,
            status=payload.status,
            parent_id=str(parent_obj["id"]) if parent_obj and parent_obj.get("id") else payload.parent_id,
            markdown_description=html_body,
        )
