"""Notion REST API client with schema discovery, single-request toggles, and 429 handling."""

from __future__ import annotations

import json
import os
import stat
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .masker import mask_secrets
from .models import TurnRecord
from .paths import HubPaths
from .store import (
    get_cached_data_source_schema,
    invalidate_cached_data_source_schema,
    set_cached_data_source_schema,
)

DEFAULT_NOTION_BASE_URL = "https://api.notion.com/v1"
NOTION_API_VERSION = "2026-12-01"
REQUIRED_NOTION_PROPERTIES = ("작업", "프로젝트", "날짜", "세션 ID")
PARENT_RELATION_CANDIDATES = ("상위 항목", "Parent item")


class NotionError(RuntimeError):
    """Base error for Notion API communication."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str = "",
        request_id: str = "",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.request_id = request_id


class NotionConfigError(NotionError):
    """Missing token or invalid data source schema."""


class NotionRateLimitError(NotionError):
    """HTTP 429 error preserving Retry-After seconds."""

    def __init__(self, message: str, retry_after_sec: int = 60, *, request_id: str = "") -> None:
        super().__init__(message, status=429, code="rate_limited", request_id=request_id)
        self.retry_after_sec = max(1, int(retry_after_sec))


HttpTransportFn = Callable[[str, str, dict[str, str], bytes | None, int], tuple[int, dict[str, str], bytes]]


def _urllib_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout_sec: int,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, resp.read()
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        data = exc.read() if exc.fp else b""
        return int(exc.code), resp_headers, data
    except urllib.error.URLError as exc:
        raise NotionError(f"Notion network error: {exc.reason}") from exc


def read_token(token_path: str) -> str:
    """Read Notion integration token from path without leaking it into errors."""
    if not token_path:
        raise NotionConfigError("Notion token_path is empty")
    resolved = Path(os.path.expanduser(token_path))
    try:
        st = resolved.stat()
    except FileNotFoundError as exc:
        raise NotionConfigError(f"Notion token file not found: {resolved}") from exc
    except PermissionError as exc:
        raise NotionConfigError(f"Notion token file inaccessible: {resolved}") from exc
    except OSError as exc:
        raise NotionConfigError(f"Failed to inspect token file {resolved}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise NotionConfigError(f"Notion token path is not a file: {resolved}")
    try:
        token = resolved.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise NotionConfigError(f"Notion token file not found: {resolved}") from exc
    except PermissionError as exc:
        raise NotionConfigError(f"Notion token file inaccessible: {resolved}") from exc
    except OSError as exc:
        raise NotionConfigError(f"Failed to read token file {resolved}: {exc}") from exc
    if not token:
        raise NotionConfigError(f"Notion token file is empty: {resolved}")
    return token


def _rich_text_obj(text: str) -> dict[str, Any]:
    # Notion limits a single text content segment to 2000 chars
    safe = mask_secrets(text or "")[:2000]
    return {"type": "text", "text": {"content": safe}}


def _plain_text_from_rich(rich: Any) -> str:
    if not isinstance(rich, list):
        return ""
    return "".join(str(seg.get("plain_text") or (seg.get("text") or {}).get("content") or "") for seg in rich if isinstance(seg, dict))


def build_turn_blocks(
    turn: TurnRecord,
    *,
    include_date_heading: bool,
    max_actions: int = 50,
) -> list[dict[str, Any]]:
    """Build single-request Notion block payload: optional heading_3 + bulleted_list_item + 3 toggles."""
    blocks: list[dict[str, Any]] = []
    if include_date_heading and turn.occurred_date:
        blocks.append(
            {
                "object": "block",
                "type": "heading_3",
                "heading_3": {"rich_text": [_rich_text_obj(f"📅 {turn.occurred_date}")]},
            }
        )

    if turn.summary.status == "done" and turn.summary.turn:
        summary_line = turn.summary.turn
    elif turn.summary.status == "failed":
        reason = turn.summary.error or "요약 오류"
        summary_line = f"(요약 실패 — {reason[:120]})"
    else:
        summary_line = turn.raw.response[:200] or "(요약 없음)"

    bullet_text = f"[{turn.occurred_time or '--:--'}] {summary_line}"

    toggles: list[dict[str, Any]] = []
    if turn.summary.decisions:
        decision_children = [
            {
                "object": "block",
                "type": "bulleted_list_item",
                "bulleted_list_item": {"rich_text": [_rich_text_obj(dec)]},
            }
            for dec in turn.summary.decisions
            if dec.strip()
        ]
        if decision_children:
            toggles.append(
                {
                    "object": "block",
                    "type": "toggle",
                    "toggle": {
                        "rich_text": [_rich_text_obj("💡 결정")],
                        "children": decision_children,
                    },
                }
            )

    if turn.summary.handoff.strip():
        toggles.append(
            {
                "object": "block",
                "type": "toggle",
                "toggle": {
                    "rich_text": [_rich_text_obj("🤝 핸드오프")],
                    "children": [
                        {
                            "object": "block",
                            "type": "paragraph",
                            "paragraph": {"rich_text": [_rich_text_obj(turn.summary.handoff.strip())]},
                        }
                    ],
                },
            }
        )

    if turn.raw.actions:
        capped = [mask_secrets(a) for a in turn.raw.actions[:max_actions]]
        code_body = "\n".join(capped)[:1990]
        toggles.append(
            {
                "object": "block",
                "type": "toggle",
                "toggle": {
                    "rich_text": [_rich_text_obj(f"🔧 파일·명령 {len(turn.raw.actions)}건")],
                    "children": [
                        {
                            "object": "block",
                            "type": "code",
                            "code": {
                                "language": "plain text",
                                "rich_text": [_rich_text_obj(code_body)],
                            },
                        }
                    ],
                },
            }
        )

    bullet_block: dict[str, Any] = {
        "object": "block",
        "type": "bulleted_list_item",
        "bulleted_list_item": {
            "rich_text": [_rich_text_obj(bullet_text)],
        },
    }
    if toggles:
        bullet_block["bulleted_list_item"]["children"] = toggles
    blocks.append(bullet_block)
    return blocks


def is_block_deleted(block: dict[str, Any]) -> bool:
    """Return True if a Notion block is trashed or archived (compatible across API versions)."""
    return bool(block.get("in_trash") or block.get("archived"))


def _normalize_notion_id(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip().replace("-", "").lower()


@dataclass
class SchemaInfo:
    """Discovered data source properties."""

    parent_relation_prop: str
    has_agent_prop: bool
    agent_prop_type: str  # "select" | "rich_text" | ""
    database_id: str = ""


class NotionClient:
    """Minimal Notion REST client backed by urllib or injectable test transport."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_NOTION_BASE_URL,
        api_version: str = NOTION_API_VERSION,
        timeout_sec: int = 30,
        transport: HttpTransportFn | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version
        self.timeout_sec = timeout_sec
        self._transport = transport or _urllib_transport

    def _request(
        self,
        method: str,
        endpoint: str,
        token: str,
        payload: dict[str, Any] | None = None,
        *,
        api_version: str | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{endpoint}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": api_version or self.api_version,
            "Content-Type": "application/json",
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        status, resp_headers, raw_bytes = self._transport(method, url, headers, body, self.timeout_sec)

        if status == 429:
            ra_raw = resp_headers.get("retry-after", "60")
            try:
                retry_sec = int(float(ra_raw))
            except ValueError:
                retry_sec = 60
            req_id = resp_headers.get("x-notion-request-id", "")
            raise NotionRateLimitError("Notion API rate limited (429)", retry_after_sec=retry_sec, request_id=req_id)

        if status >= 400:
            err_msg = ""
            err_code = ""
            req_id = resp_headers.get("x-notion-request-id", "")
            try:
                err_obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                if isinstance(err_obj, dict):
                    err_code = str(err_obj.get("code") or "")
                    err_msg = str(err_obj.get("message") or err_code or "")
                    req_id = str(err_obj.get("request_id") or req_id or "")
            except Exception:
                err_msg = raw_bytes.decode("utf-8", errors="replace")[:160]
            raise NotionError(
                f"Notion HTTP {status}: {err_msg or 'request failed'}",
                status=status,
                code=err_code,
                request_id=req_id,
            )

        if not raw_bytes:
            return {}
        decoded = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        return decoded if isinstance(decoded, dict) else {}

    def inspect_data_source(
        self,
        data_source_id: str,
        token: str,
        *,
        paths: HubPaths | None = None,
        force_refresh: bool = False,
    ) -> SchemaInfo:
        """Validate required data source properties and detect relation & optional 에이전트 attribute."""
        if paths is not None and not force_refresh:
            cached = get_cached_data_source_schema(paths, data_source_id)
            if cached and cached.get("parent_relation_prop"):
                return SchemaInfo(
                    parent_relation_prop=str(cached["parent_relation_prop"]),
                    has_agent_prop=bool(cached.get("has_agent_prop", False)),
                    agent_prop_type=str(cached.get("agent_prop_type", "")),
                    database_id=str(cached.get("database_id", "")),
                )

        ds_obj = self._request("GET", f"/data_sources/{data_source_id}", token)
        props = ds_obj.get("properties")
        if not isinstance(props, dict):
            raise NotionConfigError(f"Data source {data_source_id} returned invalid properties")

        missing = [req for req in REQUIRED_NOTION_PROPERTIES if req not in props]
        if missing:
            raise NotionConfigError(f"Data source {data_source_id} missing required properties: {', '.join(missing)}")

        rel_prop = ""
        for cand in PARENT_RELATION_CANDIDATES:
            if cand in props and isinstance(props[cand], dict) and props[cand].get("type") == "relation":
                rel_prop = cand
                break
        if not rel_prop:
            # Fallback: find any relation property
            for pname, pmeta in props.items():
                if isinstance(pmeta, dict) and pmeta.get("type") == "relation":
                    rel_prop = pname
                    break
        if not rel_prop:
            raise NotionConfigError(
                f"Data source {data_source_id} missing sub-item relation property (상위 항목 / Parent item)"
            )

        agent_meta = props.get("에이전트")
        has_agent = False
        agent_type = ""
        if isinstance(agent_meta, dict) and agent_meta.get("type") in ("select", "rich_text"):
            has_agent = True
            agent_type = str(agent_meta["type"])

        parent_obj = ds_obj.get("parent")
        parent_db_id = _normalize_notion_id(parent_obj.get("database_id")) if isinstance(parent_obj, dict) else ""

        if paths is not None:
            set_cached_data_source_schema(
                paths,
                data_source_id,
                {
                    "parent_relation_prop": rel_prop,
                    "has_agent_prop": has_agent,
                    "agent_prop_type": agent_type,
                    "database_id": parent_db_id,
                },
            )
        return SchemaInfo(
            parent_relation_prop=rel_prop,
            has_agent_prop=has_agent,
            agent_prop_type=agent_type,
            database_id=parent_db_id,
        )

    def invalidate_schema_cache(self, paths: HubPaths | None, data_source_id: str) -> None:
        """Invalidate cached schema for a data source when schema/target errors occur."""
        if paths is not None:
            invalidate_cached_data_source_schema(paths, data_source_id)

    def _base_properties(
        self,
        *,
        title: str,
        project: str,
        occurred_date: str | None,
        session_id: str,
        agent: str,
        schema: SchemaInfo,
        write_agent_property: bool,
    ) -> dict[str, Any]:
        props: dict[str, Any] = {
            "작업": {"title": [_rich_text_obj(title)]},
            "프로젝트": {"select": {"name": (project or "default")[:100]}},
            "세션 ID": {"rich_text": [_rich_text_obj(session_id)]},
        }
        if occurred_date:
            props["날짜"] = {"date": {"start": occurred_date}}
        if write_agent_property and schema.has_agent_prop:
            if schema.agent_prop_type == "select":
                props["에이전트"] = {"select": {"name": agent}}
            else:
                props["에이전트"] = {"rich_text": [_rich_text_obj(agent)]}
        return props

    def create_session_parent(
        self,
        *,
        data_source_id: str,
        token: str,
        title: str,
        turn: TurnRecord,
        schema: SchemaInfo,
        write_agent_property: bool,
    ) -> str:
        """Create a parent Notion data source row representing a session (date left empty)."""
        props = self._base_properties(
            title=title,
            project=turn.project,
            occurred_date=None,
            session_id=turn.session_id,
            agent=turn.agent,
            schema=schema,
            write_agent_property=write_agent_property,
        )
        resp = self._request(
            "POST",
            "/pages",
            token,
            {"parent": {"type": "data_source_id", "data_source_id": data_source_id}, "properties": props},
        )
        page_id = str(resp.get("id", "")).strip()
        if not page_id:
            raise NotionError("POST /pages (parent) returned no id")
        return page_id

    def update_page_title(self, page_id: str, token: str, title: str) -> None:
        """Update the title property of an existing Notion page."""
        self._request(
            "PATCH",
            f"/pages/{page_id}",
            token,
            {"properties": {"작업": {"title": [_rich_text_obj(title)]}}},
        )

    def create_day_child(
        self,
        *,
        data_source_id: str,
        token: str,
        parent_page_id: str,
        title: str,
        turn: TurnRecord,
        schema: SchemaInfo,
        write_agent_property: bool,
    ) -> str:
        """Create a daily child data source row linked to the parent session row."""
        props = self._base_properties(
            title=title,
            project=turn.project,
            occurred_date=turn.occurred_date,
            session_id=turn.session_id,
            agent=turn.agent,
            schema=schema,
            write_agent_property=write_agent_property,
        )
        props[schema.parent_relation_prop] = {"relation": [{"id": parent_page_id}]}
        resp = self._request(
            "POST",
            "/pages",
            token,
            {"parent": {"type": "data_source_id", "data_source_id": data_source_id}, "properties": props},
        )
        page_id = str(resp.get("id", "")).strip()
        if not page_id:
            raise NotionError("POST /pages (day child) returned no id")
        return page_id

    def list_block_children(self, block_id: str, token: str, *, page_size: int = 100) -> list[dict[str, Any]]:
        """Fetch all direct children of a block/page using cursor pagination."""
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            params: dict[str, Any] = {"page_size": max(1, min(int(page_size), 100))}
            if cursor:
                params["start_cursor"] = cursor
            query = urllib.parse.urlencode(params)
            resp = self._request("GET", f"/blocks/{block_id}/children?{query}", token)
            results = resp.get("results")
            if isinstance(results, list):
                for blk in results:
                    if isinstance(blk, dict):
                        items.append(blk)
            has_more = bool(resp.get("has_more"))
            next_cursor = resp.get("next_cursor")
            if not has_more or not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return items

    def find_existing_turn_bullet(
        self,
        day_page_id: str,
        token: str,
        expected_prefix_and_text: str,
        *,
        children: list[dict[str, Any]] | None = None,
    ) -> str:
        """Inspect all non-deleted direct children of day_page_id to prevent duplicate bullet creation."""
        blocks = children if children is not None else self.list_block_children(day_page_id, token)
        for blk in blocks:
            if is_block_deleted(blk) or blk.get("type") != "bulleted_list_item":
                continue
            rich = (blk.get("bulleted_list_item") or {}).get("rich_text")
            if _plain_text_from_rich(rich) == expected_prefix_and_text:
                return str(blk.get("id", ""))
        return ""

    def append_turn_children(
        self,
        day_page_id: str,
        token: str,
        blocks: list[dict[str, Any]],
        *,
        position: dict[str, Any] | None = None,
    ) -> str:
        """Append bullet + nested toggles in a single PATCH request, optionally with a 2026-03-11+ position."""
        payload: dict[str, Any] = {"children": blocks}
        if position is not None:
            payload["position"] = position
        resp = self._request(
            "PATCH",
            f"/blocks/{day_page_id}/children",
            token,
            payload,
        )
        results = resp.get("results")
        if isinstance(results, list):
            for blk in results:
                if isinstance(blk, dict) and blk.get("type") == "bulleted_list_item":
                    bid = str(blk.get("id", "")).strip()
                    if bid:
                        return bid
        raise NotionError(f"PATCH /blocks/{day_page_id}/children returned no bulleted_list_item id")

    def update_turn_bullet(self, block_id: str, token: str, new_bullet_text: str, toggles: list[dict[str, Any]] | None = None) -> None:
        """Update existing fallback bullet text on summary recovery, and append new toggles if any."""
        self._request(
            "PATCH",
            f"/blocks/{block_id}",
            token,
            {"bulleted_list_item": {"rich_text": [_rich_text_obj(new_bullet_text)]}},
        )
        if toggles:
            self._request(
                "PATCH",
                f"/blocks/{block_id}/children",
                token,
                {"children": toggles},
            )
