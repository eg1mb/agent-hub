"""Single source of truth for resolving <HUB_HOME> and runtime paths."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def resolve_hub_path(raw_path: str | Path, hub_home: Path) -> Path:
    """Resolve user-configured paths (~ expansion or relative to <HUB_HOME>)."""
    text = str(raw_path).strip()
    if text.startswith("~"):
        return Path(os.path.expanduser(text))
    candidate = Path(text)
    if candidate.is_absolute():
        return candidate
    return hub_home / candidate


@dataclass(frozen=True)
class HubPaths:
    """Resolved runtime layout under <HUB_HOME> (default ~/.agent-hub)."""

    home: Path
    config_file: Path
    default_notion_file: Path
    bin_dir: Path
    lib_dir: Path
    data_dir: Path
    turns_dir: Path
    state_dir: Path
    logs_dir: Path
    backups_dir: Path
    session_map_file: Path
    dedup_index_file: Path
    profile_status_file: Path
    worker_lock_file: Path
    db_schema_cache_file: Path
    hub_log_file: Path
    worker_log_file: Path

    @classmethod
    def from_env(cls, hub_home: str | Path | None = None) -> "HubPaths":
        """Build HubPaths using explicit override, AGENT_HUB_HOME, or ~/.agent-hub."""
        if hub_home is not None:
            base = Path(os.path.expanduser(str(hub_home)))
        else:
            env_home = os.environ.get("AGENT_HUB_HOME", "").strip()
            base = Path(os.path.expanduser(env_home)) if env_home else Path.home() / ".agent-hub"
        data_dir = base / "data"
        state_dir = data_dir / "state"
        logs_dir = data_dir / "logs"
        return cls(
            home=base,
            config_file=base / "config.json",
            default_notion_file=base / ".notion-logger.json",
            bin_dir=base / "bin",
            lib_dir=base / "lib",
            data_dir=data_dir,
            turns_dir=data_dir / "turns",
            state_dir=state_dir,
            logs_dir=logs_dir,
            backups_dir=data_dir / "backups",
            session_map_file=state_dir / "session_map.json",
            dedup_index_file=state_dir / "dedup_index.json",
            profile_status_file=state_dir / "profile_status.json",
            worker_lock_file=state_dir / "worker.lock",
            db_schema_cache_file=state_dir / "db_schema_cache.json",
            hub_log_file=logs_dir / "hub.log",
            worker_log_file=logs_dir / "worker.log",
        )
