"""Core dataclasses and JSON serialization models for agent-hub."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


DEFAULT_RETRY_BACKOFF_SEC = [30, 120, 600, 1800, 7200]
DEFAULT_SUMMARY_MODEL = "gemini-4-hydrogen-medium"


@dataclass
class AllowlistEntry:
    """Path entry allowing fallback to the global default Notion DB."""

    path: str
    mode: str = "prefix"  # "prefix" | "exact"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AllowlistEntry":
        mode = str(raw.get("mode", "prefix")).strip().lower()
        if mode not in ("prefix", "exact"):
            mode = "prefix"
        return cls(path=str(raw.get("path", "")).strip(), mode=mode)


@dataclass
class ProfileEntry:
    """Registered agent configuration profile directory."""

    agent: str
    name: str
    path: str
    enabled: bool = True

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ProfileEntry":
        return cls(
            agent=str(raw.get("agent", "")).strip(),
            name=str(raw.get("name", "default")).strip(),
            path=str(raw.get("path", "")).strip(),
            enabled=bool(raw.get("enabled", True)),
        )


@dataclass
class HubConfig:
    """Global <HUB_HOME>/config.json model."""

    schema_version: int = 1
    default_notion_config: str = ".notion-logger.json"
    default_db_allowlist: list[AllowlistEntry] = field(default_factory=list)
    notion: dict[str, Any] = field(
        default_factory=lambda: {
            "token_path": "~/keyfiles/notion_token.txt",
            "api_version": "2022-06-28",
            "timeout_sec": 30,
            "write_agent_property": False,
        }
    )
    summary: dict[str, Any] = field(
        default_factory=lambda: {
            "enabled": True,
            "model": DEFAULT_SUMMARY_MODEL,
            "print_timeout": "60s",
            "worker_timeout_sec": 90,
            "max_prompt_chars": 3000,
            "max_response_head_chars": 2000,
            "max_response_tail_chars": 2000,
            "max_actions_in_prompt": 30,
            "max_retries": 5,
            "retry_backoff_sec": list(DEFAULT_RETRY_BACKOFF_SEC),
            "isolate_cwd": True,
            "disable_tools": True,
        }
    )
    subagent_policy: str = "skip"
    non_interactive_policy: str = "skip"
    worker: dict[str, Any] = field(
        default_factory=lambda: {
            "max_retries": 5,
            "retry_backoff_sec": list(DEFAULT_RETRY_BACKOFF_SEC),
            "max_actions_in_log": 50,
        }
    )
    profiles: list[ProfileEntry] = field(default_factory=list)

    @classmethod
    def default(cls) -> "HubConfig":
        """Build default config without mutating user-specific paths."""
        return cls(
            default_db_allowlist=[],
            profiles=[
                ProfileEntry(agent="claude", name="default", path="~/.claude", enabled=True),
                ProfileEntry(agent="codex", name="default", path="~/.codex", enabled=True),
                ProfileEntry(agent="agy", name="default", path="~/.gemini/config", enabled=True),
            ],
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "HubConfig":
        """Merge raw config JSON with defaults for forward/backward compatibility."""
        base = cls.default()
        notion = dict(base.notion)
        if isinstance(raw.get("notion"), dict):
            notion.update(raw["notion"])
        summary = dict(base.summary)
        if isinstance(raw.get("summary"), dict):
            summary.update(raw["summary"])
        worker = dict(base.worker)
        if isinstance(raw.get("worker"), dict):
            worker.update(raw["worker"])

        allowlist_raw = raw.get("default_db_allowlist")
        allowlist: list[AllowlistEntry] = []
        if isinstance(allowlist_raw, list):
            for item in allowlist_raw:
                if isinstance(item, dict) and str(item.get("path", "")).strip():
                    allowlist.append(AllowlistEntry.from_dict(item))
                elif isinstance(item, str) and item.strip():
                    allowlist.append(AllowlistEntry(path=item.strip(), mode="prefix"))

        profiles_raw = raw.get("profiles")
        if isinstance(profiles_raw, list):
            profiles = [
                ProfileEntry.from_dict(item)
                for item in profiles_raw
                if isinstance(item, dict) and str(item.get("agent", "")).strip()
            ]
        else:
            profiles = list(base.profiles)

        return cls(
            schema_version=int(raw.get("schema_version", base.schema_version)),
            default_notion_config=str(raw.get("default_notion_config", base.default_notion_config)),
            default_db_allowlist=allowlist,
            notion=notion,
            summary=summary,
            subagent_policy=str(raw.get("subagent_policy", base.subagent_policy)),
            non_interactive_policy=str(raw.get("non_interactive_policy", base.non_interactive_policy)),
            worker=worker,
            profiles=profiles,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict."""
        return {
            "schema_version": self.schema_version,
            "default_notion_config": self.default_notion_config,
            "default_db_allowlist": [asdict(entry) for entry in self.default_db_allowlist],
            "notion": dict(self.notion),
            "summary": dict(self.summary),
            "subagent_policy": self.subagent_policy,
            "non_interactive_policy": self.non_interactive_policy,
            "worker": dict(self.worker),
            "profiles": [asdict(p) for p in self.profiles],
        }


@dataclass
class NotionTarget:
    """Resolved Notion destination attached to a local turn."""

    source: str  # "repo" | "default" | "none" | "error"
    config_path: str = ""
    database_id: str = ""
    token_path: str = ""
    error: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "NotionTarget":
        return cls(
            source=str(raw.get("source", "none")),
            config_path=str(raw.get("config_path", "")),
            database_id=str(raw.get("database_id", "")),
            token_path=str(raw.get("token_path", "")),
            error=str(raw.get("error", "")),
        )


@dataclass
class RawTurn:
    """Unmodified user prompt, response, and file/command actions."""

    prompt: str = ""
    response: str = ""
    actions: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RawTurn":
        actions = raw.get("actions")
        return cls(
            prompt=str(raw.get("prompt", "")),
            response=str(raw.get("response", "")),
            actions=[str(a) for a in actions] if isinstance(actions, list) else [],
        )


@dataclass
class SummaryBlock:
    """Async summarization state and structured output."""

    status: str = "pending"  # "pending" | "done" | "retry_wait" | "failed" | "skipped"
    model: str = DEFAULT_SUMMARY_MODEL
    title: str = ""
    turn: str = ""
    decisions: list[str] = field(default_factory=list)
    handoff: str = ""
    agy_conversation_id: str = ""
    retry_count: int = 0
    next_retry_at: str = ""
    error: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SummaryBlock":
        decisions = raw.get("decisions")
        return cls(
            status=str(raw.get("status", "pending")),
            model=str(raw.get("model", DEFAULT_SUMMARY_MODEL)),
            title=str(raw.get("title", "")),
            turn=str(raw.get("turn", "")),
            decisions=[str(d) for d in decisions] if isinstance(decisions, list) else [],
            handoff=str(raw.get("handoff", "")),
            agy_conversation_id=str(raw.get("agy_conversation_id", "")),
            retry_count=int(raw.get("retry_count", 0)),
            next_retry_at=str(raw.get("next_retry_at", "")),
            error=str(raw.get("error", "")),
        )


@dataclass
class NotionSyncState:
    """Async Notion upload status."""

    status: str = "pending"  # "pending" | "synced" | "retry_wait" | "failed" | "local_only"
    parent_page_id: str = ""
    day_page_id: str = ""
    turn_block_id: str = ""
    retry_count: int = 0
    next_retry_at: str = ""
    last_error: str = ""
    synced_at: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "NotionSyncState":
        return cls(
            status=str(raw.get("status", "pending")),
            parent_page_id=str(raw.get("parent_page_id", "")),
            day_page_id=str(raw.get("day_page_id", "")),
            turn_block_id=str(raw.get("turn_block_id", "")),
            retry_count=int(raw.get("retry_count", 0)),
            next_retry_at=str(raw.get("next_retry_at", "")),
            last_error=str(raw.get("last_error", "")),
            synced_at=str(raw.get("synced_at", "")),
        )


@dataclass
class TurnRecord:
    """Schema v1 turn record stored under data/turns/YYYY-MM-DD/."""

    schema_version: int
    turn_key: str
    dedup_key: str
    agent: str
    profile: str
    session_id: str
    turn_id: str
    response_id: str
    is_subagent: bool
    cwd: str
    project_root: str
    project: str
    rex_block: str
    occurred_at: str
    occurred_date: str
    occurred_time: str
    notion_target: NotionTarget
    raw: RawTurn
    summary: SummaryBlock
    notion: NotionSyncState
    agent_meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TurnRecord":
        meta_raw = raw.get("agent_meta")
        agent_meta: dict[str, Any] = dict(meta_raw) if isinstance(meta_raw, dict) else {}
        # Backward compatibility for legacy flat top-level keys
        for legacy_key in ("root_conversation_id", "fully_idle", "background_tasks_count", "termination_reason"):
            if legacy_key in raw and legacy_key not in agent_meta:
                val = raw[legacy_key]
                if val is not None and val != "" and not (legacy_key == "background_tasks_count" and val == 0):
                    agent_meta[legacy_key] = val
        return cls(
            schema_version=int(raw.get("schema_version", 1)),
            turn_key=str(raw.get("turn_key", "")),
            dedup_key=str(raw.get("dedup_key", "")),
            agent=str(raw.get("agent", "")),
            profile=str(raw.get("profile", "default")),
            session_id=str(raw.get("session_id", "")),
            turn_id=str(raw.get("turn_id", "")),
            response_id=str(raw.get("response_id", "")),
            is_subagent=bool(raw.get("is_subagent", False)),
            cwd=str(raw.get("cwd", "")),
            project_root=str(raw.get("project_root", "")),
            project=str(raw.get("project", "")),
            rex_block=str(raw.get("rex_block", "")),
            occurred_at=str(raw.get("occurred_at", "")),
            occurred_date=str(raw.get("occurred_date", "")),
            occurred_time=str(raw.get("occurred_time", "")),
            notion_target=NotionTarget.from_dict(raw.get("notion_target") or {}),
            raw=RawTurn.from_dict(raw.get("raw") or {}),
            summary=SummaryBlock.from_dict(raw.get("summary") or {}),
            notion=NotionSyncState.from_dict(raw.get("notion") or {}),
            agent_meta=agent_meta,
        )


@dataclass
class AdapterExtract:
    """Normalized turn extraction output returned by each agent adapter."""

    skip: bool
    skip_reason: str = ""
    agent: str = ""
    session_id: str = ""
    turn_id: str = ""
    response_id: str = ""
    is_subagent: bool = False
    is_non_interactive: bool = False
    cwd: str = ""
    prompt: str = ""
    response: str = ""
    actions: list[str] = field(default_factory=list)
    new_action_cursor: int = 0
    transcript_path: str = ""
    agent_meta: dict[str, Any] = field(default_factory=dict)
