"""Local turn persistence, locked state indexes, and strictly read-only queries."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import TurnRecord
from .paths import HubPaths
from .platform_compat import atomic_write_json, ensure_dir, file_lock, is_subpath, normalize_path

_MAX_DEDUP_KEYS = 5000
_MAX_TURN_CURSORS = 2000


def turn_file_path(paths: HubPaths, turn: TurnRecord) -> Path:
    """Compute canonical <HUB_HOME>/data/turns/YYYY-MM-DD/<HHMMSS>_<agent>_<hash>.json."""
    date_part = turn.occurred_date or datetime.now().strftime("%Y-%m-%d")
    time_digits = turn.occurred_time.replace(":", "")
    if len(time_digits) == 4:
        hhmmss = time_digits + "00"
    elif len(time_digits) >= 6:
        hhmmss = time_digits[:6]
    else:
        hhmmss = datetime.now().strftime("%H%M%S")
    # Use occurred_at second precision if available
    if len(turn.occurred_at) >= 19 and turn.occurred_at[10] in ("T", " "):
        hhmmss = turn.occurred_at[11:19].replace(":", "")
    short_hash = hashlib.sha256(turn.dedup_key.encode("utf-8")).hexdigest()[:8]
    return paths.turns_dir / date_part / f"{hhmmss}_{turn.agent}_{short_hash}.json"


def make_turn_key(occurred_at: str, agent: str, dedup_key: str) -> str:
    """Build compact unique turn_key preserving occurred_at timestamp."""
    stamp = occurred_at[:19].replace("-", "").replace(":", "")
    if not stamp:
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    short_hash = hashlib.sha256(dedup_key.encode("utf-8")).hexdigest()[:8]
    return f"{stamp}_{agent}_{short_hash}"


def save_turn(paths: HubPaths, turn: TurnRecord) -> Path:
    """Atomically write a new turn file with 0700 dirs and 0600 file permissions."""
    ensure_dir(paths.turns_dir, mode=0o700)
    target = turn_file_path(paths, turn)
    if target.exists():
        # Extremely unlikely collision: disambiguate filename
        suffix = hashlib.sha256(f"{turn.turn_key}:{turn.dedup_key}".encode("utf-8")).hexdigest()[:4]
        target = target.with_name(f"{target.stem}_{suffix}.json")
    atomic_write_json(target, turn.to_dict(), mode=0o600, dir_mode=0o700)
    return target


def update_turn(path: Path, turn: TurnRecord) -> None:
    """Atomically update an existing turn JSON file."""
    atomic_write_json(path, turn.to_dict(), mode=0o600, dir_mode=0o700)


def read_turn(path: Path) -> TurnRecord | None:
    """Read a turn JSON file safely without side effects."""
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            return None
        return TurnRecord.from_dict(raw)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Pure read-only queries (0 writes, 0 locks — safe inside sandboxes)
# ---------------------------------------------------------------------------


def iter_turn_files(paths: HubPaths, *, reverse: bool = True) -> list[Path]:
    """List turn JSON files ordered chronologically by date dir and filename."""
    if not paths.turns_dir.is_dir():
        return []
    files: list[Path] = []
    for day_dir in sorted(paths.turns_dir.iterdir(), reverse=reverse):
        if not day_dir.is_dir():
            continue
        day_files = sorted(
            (p for p in day_dir.iterdir() if p.is_file() and p.suffix == ".json" and not p.name.startswith(".")),
            reverse=reverse,
        )
        files.extend(day_files)
    return files


def query_turns(
    paths: HubPaths,
    *,
    project_root: str | None = None,
    path_filter: str | None = None,
    all_projects: bool = False,
    agent: str | None = None,
    project: str | None = None,
    limit: int | None = 10,
) -> list[tuple[Path, TurnRecord]]:
    """Pure read-only scan of turn records matching filters (newest first)."""
    norm_root = str(normalize_path(project_root)) if (project_root and not all_projects) else None
    norm_path = normalize_path(path_filter) if (path_filter and not all_projects) else None

    matched: list[tuple[Path, TurnRecord]] = []
    for file_path in iter_turn_files(paths, reverse=True):
        turn = read_turn(file_path)
        if turn is None:
            continue
        if norm_root is not None:
            turn_root = str(normalize_path(turn.project_root or turn.cwd)) if (turn.project_root or turn.cwd) else ""
            if turn_root != norm_root:
                continue
        if norm_path is not None:
            turn_root_p = normalize_path(turn.project_root) if turn.project_root else None
            turn_cwd_p = normalize_path(turn.cwd) if turn.cwd else None
            matches_root = turn_root_p is not None and is_subpath(turn_root_p, norm_path)
            matches_cwd = turn_cwd_p is not None and is_subpath(turn_cwd_p, norm_path)
            if not (matches_root or matches_cwd):
                continue
        if agent and turn.agent != agent:
            continue
        if project and turn.project != project:
            continue
        matched.append((file_path, turn))
        if limit is not None and len(matched) >= limit:
            break
    return matched


def find_turn_by_prefix(paths: HubPaths, prefix: str) -> tuple[Path, TurnRecord] | None:
    """Find a turn matching exact turn_key or unique prefix (newest first on ambiguity fallback)."""
    needle = prefix.strip()
    if not needle:
        return None
    for file_path in iter_turn_files(paths, reverse=True):
        turn = read_turn(file_path)
        if turn is None:
            continue
        if turn.turn_key == needle or turn.turn_key.startswith(needle) or file_path.stem.startswith(needle):
            return file_path, turn
    return None


# ---------------------------------------------------------------------------
# Locked state files (dedup_index, session_map, profile_status, db_schema_cache)
# ---------------------------------------------------------------------------


def _read_json_dict(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.is_file():
        return dict(default)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else dict(default)
    except Exception:
        return dict(default)


def _dedup_lock_path(paths: HubPaths) -> Path:
    return paths.state_dir / "dedup_index.lock"


def get_turn_cursor(paths: HubPaths, scope_key: str) -> int:
    """Return previously recorded last_action_cursor for agent:session:turn, else 0."""
    data = _read_json_dict(paths.dedup_index_file, {"schema_version": 1, "dedup_keys": {}, "turn_cursors": {}})
    cursors = data.get("turn_cursors") or {}
    val = cursors.get(scope_key, 0)
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def check_and_record_dedup(
    paths: HubPaths,
    *,
    dedup_key: str,
    scope_key: str,
    new_cursor: int,
    timestamp: str,
) -> bool:
    """Return True if dedup_key is new (and record it + updated cursor); False if duplicate."""
    with file_lock(_dedup_lock_path(paths), blocking=True):
        data = _read_json_dict(
            paths.dedup_index_file,
            {"schema_version": 1, "dedup_keys": {}, "turn_cursors": {}},
        )
        dedup_keys = data.get("dedup_keys")
        if not isinstance(dedup_keys, dict):
            dedup_keys = {}
        turn_cursors = data.get("turn_cursors")
        if not isinstance(turn_cursors, dict):
            turn_cursors = {}

        if dedup_key in dedup_keys:
            return False

        dedup_keys[dedup_key] = timestamp
        if len(dedup_keys) > _MAX_DEDUP_KEYS:
            # Trim oldest entries (dict preserves insertion order in Python 3.7+)
            excess = len(dedup_keys) - _MAX_DEDUP_KEYS
            for k in list(dedup_keys.keys())[:excess]:
                dedup_keys.pop(k, None)

        prev_cursor = 0
        try:
            prev_cursor = int(turn_cursors.get(scope_key, 0))
        except (TypeError, ValueError):
            prev_cursor = 0
        turn_cursors[scope_key] = max(prev_cursor, int(new_cursor))
        if len(turn_cursors) > _MAX_TURN_CURSORS:
            excess = len(turn_cursors) - _MAX_TURN_CURSORS
            for k in list(turn_cursors.keys())[:excess]:
                turn_cursors.pop(k, None)

        data["schema_version"] = 1
        data["dedup_keys"] = dedup_keys
        data["turn_cursors"] = turn_cursors
        atomic_write_json(paths.dedup_index_file, data, mode=0o600, dir_mode=0o700)
        return True


def save_turn_if_new(
    paths: HubPaths,
    *,
    turn: TurnRecord,
    dedup_key: str,
    scope_key: str,
    new_cursor: int,
    timestamp: str,
) -> Path | None:
    """Check dedup under lock, write the turn file FIRST, then record dedup_index only if save succeeded."""
    with file_lock(_dedup_lock_path(paths), blocking=True):
        data = _read_json_dict(
            paths.dedup_index_file,
            {"schema_version": 1, "dedup_keys": {}, "turn_cursors": {}},
        )
        dedup_keys = data.get("dedup_keys")
        if not isinstance(dedup_keys, dict):
            dedup_keys = {}
        turn_cursors = data.get("turn_cursors")
        if not isinstance(turn_cursors, dict):
            turn_cursors = {}

        if dedup_key in dedup_keys:
            return None

        saved_path = save_turn(paths, turn)

        dedup_keys[dedup_key] = timestamp
        if len(dedup_keys) > _MAX_DEDUP_KEYS:
            excess = len(dedup_keys) - _MAX_DEDUP_KEYS
            for k in list(dedup_keys.keys())[:excess]:
                dedup_keys.pop(k, None)

        prev_cursor = 0
        try:
            prev_cursor = int(turn_cursors.get(scope_key, 0))
        except (TypeError, ValueError):
            prev_cursor = 0
        turn_cursors[scope_key] = max(prev_cursor, int(new_cursor))
        if len(turn_cursors) > _MAX_TURN_CURSORS:
            excess = len(turn_cursors) - _MAX_TURN_CURSORS
            for k in list(turn_cursors.keys())[:excess]:
                turn_cursors.pop(k, None)

        data["schema_version"] = 1
        data["dedup_keys"] = dedup_keys
        data["turn_cursors"] = turn_cursors
        atomic_write_json(paths.dedup_index_file, data, mode=0o600, dir_mode=0o700)
        return saved_path


def _session_map_lock_path(paths: HubPaths) -> Path:
    return paths.state_dir / "session_map.lock"


def load_session_map(paths: HubPaths) -> dict[str, Any]:
    """Read session_map.json mappings."""
    data = _read_json_dict(paths.session_map_file, {"schema_version": 1, "mappings": {}})
    mappings = data.get("mappings")
    return mappings if isinstance(mappings, dict) else {}


def get_session_entry(paths: HubPaths, map_key: str) -> dict[str, Any] | None:
    """Get a single session_map entry safely under lock."""
    with file_lock(_session_map_lock_path(paths), blocking=True):
        mappings = load_session_map(paths)
        entry = mappings.get(map_key)
        return dict(entry) if isinstance(entry, dict) else None


def update_session_entry(paths: HubPaths, map_key: str, entry: dict[str, Any]) -> None:
    """Locked read-modify-write update of one {db_id}:{agent}:{session_id} entry."""
    with file_lock(_session_map_lock_path(paths), blocking=True):
        data = _read_json_dict(paths.session_map_file, {"schema_version": 1, "mappings": {}})
        mappings = data.get("mappings")
        if not isinstance(mappings, dict):
            mappings = {}
        mappings[map_key] = entry
        data["schema_version"] = 1
        data["mappings"] = mappings
        atomic_write_json(paths.session_map_file, data, mode=0o600, dir_mode=0o700)


def _profile_status_lock_path(paths: HubPaths) -> Path:
    return paths.state_dir / "profile_status.lock"


def load_profile_status(paths: HubPaths) -> dict[str, Any]:
    """Read profile_status.json safely (0 writes)."""
    return _read_json_dict(
        paths.profile_status_file,
        {
            "schema_version": 1,
            "profiles": {},
        },
    )


def record_profile_seen(
    paths: HubPaths,
    *,
    agent: str,
    profile: str,
    result: str,
    timestamp: str,
    cwd: str = "",
) -> None:
    """Record last_seen_at and latest hook status for a profile."""
    key = f"{agent}:{profile}"
    with file_lock(_profile_status_lock_path(paths), blocking=True):
        data = load_profile_status(paths)
        profiles = data.get("profiles")
        if not isinstance(profiles, dict):
            profiles = {}
        profiles[key] = {
            "agent": agent,
            "profile": profile,
            "last_seen_at": timestamp,
            "last_result": result,
            "last_cwd": cwd,
        }
        data["schema_version"] = 1
        data["profiles"] = profiles
        atomic_write_json(paths.profile_status_file, data, mode=0o600, dir_mode=0o700)


def _schema_cache_lock_path(paths: HubPaths) -> Path:
    return paths.state_dir / "db_schema_cache.lock"


def get_cached_data_source_schema(paths: HubPaths, data_source_id: str) -> dict[str, Any] | None:
    """Read cached Notion data source schema entry (schema_version=2)."""
    data = _read_json_dict(paths.db_schema_cache_file, {"schema_version": 2, "data_sources": {}})
    if data.get("schema_version") != 2:
        return None
    sources = data.get("data_sources")
    if isinstance(sources, dict) and isinstance(sources.get(data_source_id), dict):
        return dict(sources[data_source_id])
    return None


def set_cached_data_source_schema(paths: HubPaths, data_source_id: str, schema_info: dict[str, Any]) -> None:
    """Save Notion data source schema entry atomically under lock."""
    with file_lock(_schema_cache_lock_path(paths), blocking=True):
        data = _read_json_dict(paths.db_schema_cache_file, {"schema_version": 2, "data_sources": {}})
        sources = data.get("data_sources") if data.get("schema_version") == 2 else {}
        if not isinstance(sources, dict):
            sources = {}
        sources[data_source_id] = schema_info
        out = {"schema_version": 2, "data_sources": sources}
        atomic_write_json(paths.db_schema_cache_file, out, mode=0o600, dir_mode=0o700)


def invalidate_cached_data_source_schema(paths: HubPaths, data_source_id: str) -> None:
    """Remove a single cached Notion data source schema entry atomically."""
    with file_lock(_schema_cache_lock_path(paths), blocking=True):
        data = _read_json_dict(paths.db_schema_cache_file, {"schema_version": 2, "data_sources": {}})
        if data.get("schema_version") != 2:
            return
        sources = data.get("data_sources")
        if not isinstance(sources, dict) or data_source_id not in sources:
            return
        sources.pop(data_source_id, None)
        out = {"schema_version": 2, "data_sources": sources}
        atomic_write_json(paths.db_schema_cache_file, out, mode=0o600, dir_mode=0o700)
