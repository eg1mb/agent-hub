"""Notion REST API client with schema discovery, single-request toggles, and 429 handling."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .masker import mask_secrets
from .models import TurnRecord
from .paths import HubPaths
from .store import get_cached_db_schema, set_cached_db_schema

DEFAULT_NOTION_BASE_URL = "https://api.notion.com/v1"
REQUIRED_NOTION_PROPERTIES = ("작업", "프로젝트", "날짜", "세션 ID")
PARENT_RELATION_CANDIDATES = ("상위 항목", "Parent item")


class NotionError(RuntimeError):
    """Base error for Notion API communication."""


class NotionConfigError(NotionError):
    """Missing token or invalid database schema."""


class NotionRateLimitError(NotionError):
    """HTTP 429 error preserving Retry-After seconds."""

    def __init__(self, message: str, retry_after_sec: int = 60) -> None:
        super().__init__(message)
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
    if not resolved.is_file():
        raise NotionConfigError(f"Notion token file not found: {resolved}")
    try:
        token = resolved.read_text(encoding="utf-8").strip()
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


@dataclass
class SchemaInfo:
    """Discovered database properties."""

    parent_relation_prop: str
    has_agent_prop: bool
    agent_prop_type: str  # "select" | "rich_text" | ""


class NotionClient:
    """Minimal Notion REST client backed by urllib or injectable test transport."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_NOTION_BASE_URL,
        api_version: str = "2022-06-28",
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
    ) -> dict[str, Any]:
        url = f"{self.base_url}{endpoint}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": self.api_version,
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
            raise NotionRateLimitError("Notion API rate limited (429)", retry_after_sec=retry_sec)

        if status >= 400:
            err_msg = ""
            try:
                err_obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                if isinstance(err_obj, dict):
                    err_msg = str(err_obj.get("message") or err_obj.get("code") or "")
            except Exception:
                err_msg = raw_bytes.decode("utf-8", errors="replace")[:160]
            raise NotionError(f"Notion HTTP {status}: {err_msg or 'request failed'}")

        if not raw_bytes:
            return {}
        decoded = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        return decoded if isinstance(decoded, dict) else {}

    def inspect_database(self, database_id: str, token: str, *, paths: HubPaths | None = None) -> SchemaInfo:
        """Validate required DB properties and detect relation & optional 에이전트 attribute."""
        if paths is not None:
            cached = get_cached_db_schema(paths, database_id)
            if cached and cached.get("parent_relation_prop"):
                return SchemaInfo(
                    parent_relation_prop=str(cached["parent_relation_prop"]),
                    has_agent_prop=bool(cached.get("has_agent_prop", False)),
                    agent_prop_type=str(cached.get("agent_prop_type", "")),
                )

        db_obj = self._request("GET", f"/databases/{database_id}", token)
        props = db_obj.get("properties")
        if not isinstance(props, dict):
            raise NotionConfigError(f"Database {database_id} returned invalid properties")

        missing = [req for req in REQUIRED_NOTION_PROPERTIES if req not in props]
        if missing:
            raise NotionConfigError(f"Database {database_id} missing required properties: {', '.join(missing)}")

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
                f"Database {database_id} missing sub-item relation property (상위 항목 / Parent item)"
            )

        agent_meta = props.get("에이전트")
        has_agent = False
        agent_type = ""
        if isinstance(agent_meta, dict) and agent_meta.get("type") in ("select", "rich_text"):
            has_agent = True
            agent_type = str(agent_meta["type"])

        if paths is not None:
            set_cached_db_schema(
                paths,
                database_id,
                {
                    "parent_relation_prop": rel_prop,
                    "has_agent_prop": has_agent,
                    "agent_prop_type": agent_type,
                },
            )
        return SchemaInfo(parent_relation_prop=rel_prop, has_agent_prop=has_agent, agent_prop_type=agent_type)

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
        database_id: str,
        token: str,
        title: str,
        turn: TurnRecord,
        schema: SchemaInfo,
        write_agent_property: bool,
    ) -> str:
        """Create a parent Notion database row representing a session (date left empty)."""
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
            {"parent": {"database_id": database_id}, "properties": props},
        )
        page_id = str(resp.get("id", "")).strip()
        if not page_id:
            raise NotionError("POST /pages (parent) returned no id")
        return page_id

    def update_page_title(self, page_id: str, token: str, title: str) -> None:
        """Update the title property of an existing Notion database page."""
        self._request(
            "PATCH",
            f"/pages/{page_id}",
            token,
            {"properties": {"작업": {"title": [_rich_text_obj(title)]}}},
        )

    def create_day_child(
        self,
        *,
        database_id: str,
        token: str,
        parent_page_id: str,
        title: str,
        turn: TurnRecord,
        schema: SchemaInfo,
        write_agent_property: bool,
    ) -> str:
        """Create a daily child database row linked to the parent session row."""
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
            {"parent": {"database_id": database_id}, "properties": props},
        )
        page_id = str(resp.get("id", "")).strip()
        if not page_id:
            raise NotionError("POST /pages (day child) returned no id")
        return page_id

    def find_existing_turn_bullet(self, day_page_id: str, token: str, expected_prefix_and_text: str) -> str:
        """Inspect children of day_page_id to prevent duplicate bullet creation on uncertain retries."""
        resp = self._request("GET", f"/blocks/{day_page_id}/children?page_size=50", token)
        results = resp.get("results")
        if not isinstance(results, list):
            return ""
        for blk in results:
            if not isinstance(blk, dict) or blk.get("type") != "bulleted_list_item":
                continue
            rich = (blk.get("bulleted_list_item") or {}).get("rich_text")
            if _plain_text_from_rich(rich) == expected_prefix_and_text:
                return str(blk.get("id", ""))
        return ""

    def append_turn_children(self, day_page_id: str, token: str, blocks: list[dict[str, Any]]) -> str:
        """Append heading (if any) + bullet + nested toggles in a single PATCH request."""
        resp = self._request(
            "PATCH",
            f"/blocks/{day_page_id}/children",
            token,
            {"children": blocks},
        )
        results = resp.get("results")
        if isinstance(results, list):
            for blk in results:
                if isinstance(blk, dict) and blk.get("type") == "bulleted_list_item":
                    return str(blk.get("id", ""))
        return ""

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
