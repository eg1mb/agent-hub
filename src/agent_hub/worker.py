"""Detached async turn processor, post-unlock rescan, ordered Notion upload, and hub sync."""

from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import load_config, resolve_target
from .models import DEFAULT_MAX_ACTIONS_IN_LOG, DEFAULT_SUMMARY_AGENT, HubConfig, TurnRecord
from .notion_client import (
    NotionClient,
    NotionConfigError,
    NotionError,
    NotionRateLimitError,
    build_turn_blocks,
    is_block_deleted,
    read_token,
)
from .paths import HubPaths
from .platform_compat import LockBusyError, file_lock
from .store import (
    get_cached_data_source_schema,
    get_session_entry,
    iter_turn_files,
    read_turn,
    update_session_entry,
    update_turn,
)
from .summarizer import SummaryResult, summarize_turn

SummarizeFn = Callable[[TurnRecord, HubConfig, str], SummaryResult]
SleepFn = Callable[[float], None]

_TRANSIENT_RETRY_SLEEP_SEC = 1.0
_MAX_INPROCESS_RETRY_AFTER_SEC = 15


def _now(now_fn: Callable[[], datetime] | None = None) -> datetime:
    if now_fn is not None:
        return now_fn()
    return datetime.now().astimezone()


def _transient_retry_delay(exc: Exception) -> float | None:
    """Return short sleep seconds for a 1-shot in-process retry, or None to mark failed immediately."""
    if isinstance(exc, NotionRateLimitError):
        if exc.retry_after_sec <= _MAX_INPROCESS_RETRY_AFTER_SEC:
            return float(exc.retry_after_sec)
        return None
    if isinstance(exc, NotionConfigError):
        return None
    if isinstance(exc, NotionError):
        if exc.status is None or exc.status >= 500:
            return _TRANSIENT_RETRY_SLEEP_SEC
        return None
    return None


def _default_summarize(turn: TurnRecord, cfg: HubConfig, current_title: str) -> SummaryResult:
    return summarize_turn(turn, cfg, current_title=current_title)


def _turn_order_key(turn: TurnRecord) -> tuple[float, str]:
    """Deterministic chronological ordering key normalized to epoch seconds + turn_key tie-breaker."""
    raw = (turn.occurred_at or "").strip()
    if raw:
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
            return dt.timestamp(), turn.turn_key
        except ValueError:
            pass
    return 0.0, turn.turn_key


def _hol_group_key(turn: TurnRecord) -> tuple[str, str, str, str] | None:
    """Head-of-line ordering group: same (data_source_id, agent, session_id, occurred_date)."""
    ds_id = turn.notion_target.data_source_id
    if turn.notion_target.source not in ("repo", "default") or not ds_id or not turn.session_id:
        return None
    return (ds_id, turn.agent, turn.session_id, turn.occurred_date)


def _blocks_subsequent_notion(turn: TurnRecord) -> bool:
    """Return True if an un-uploaded earlier turn should hold later turns' new Notion uploads."""
    if _hol_group_key(turn) is None:
        return False
    if turn.notion.turn_block_id:
        return False
    return turn.summary.status in ("pending", "retry_wait") or turn.notion.status in ("pending", "retry_wait")


def _norm_block_id(raw: str) -> str:
    return raw.strip().replace("-", "").lower()


def _compute_insert_position(
    remote_children: list[dict[str, Any]],
    earlier_synced: list[TurnRecord],
    later_synced: list[TurnRecord],
) -> dict[str, Any] | None:
    """Compute Notion 2026-03-11+ `position` object for inserting a delayed/older turn in chronological order."""
    alive = [blk for blk in remote_children if not is_block_deleted(blk) and str(blk.get("id", "")).strip()]
    id_to_canonical: dict[str, str] = {}
    id_to_index: dict[str, int] = {}
    for idx, blk in enumerate(alive):
        canon = str(blk["id"]).strip()
        norm = _norm_block_id(canon)
        if norm:
            id_to_canonical[norm] = canon
            id_to_index[norm] = idx

    anchor_canon = ""
    for sibling in reversed(earlier_synced):
        norm = _norm_block_id(sibling.notion.turn_block_id)
        if norm and norm in id_to_canonical:
            anchor_canon = id_to_canonical[norm]
            break

    alive_later_indices = [
        id_to_index[norm]
        for sibling in later_synced
        if (norm := _norm_block_id(sibling.notion.turn_block_id)) and norm in id_to_index
    ]

    if not alive_later_indices:
        if anchor_canon and id_to_index[_norm_block_id(anchor_canon)] < len(alive) - 1:
            return {"type": "after_block", "after_block": {"id": anchor_canon}}
        return None

    if anchor_canon:
        return {"type": "after_block", "after_block": {"id": anchor_canon}}

    first_later_idx = min(alive_later_indices)
    leading_heading_id = ""
    for blk in alive[:first_later_idx]:
        if blk.get("type") == "heading_3":
            leading_heading_id = str(blk["id"]).strip()
        else:
            break
    if leading_heading_id:
        return {"type": "after_block", "after_block": {"id": leading_heading_id}}
    return {"type": "start"}


def _load_ordered_turns(paths: HubPaths) -> list[tuple[Path, TurnRecord]]:
    items: list[tuple[Path, TurnRecord]] = []
    for path in iter_turn_files(paths, reverse=False):
        turn = read_turn(path)
        if turn is not None:
            items.append((path, turn))
    items.sort(key=lambda item: (_turn_order_key(item[1]), str(item[0])))
    return items


def _needs_work(turn: TurnRecord, *, hol_blocked: bool = False) -> bool:
    if turn.summary.status in ("pending", "retry_wait"):
        return True
    if turn.summary.status in ("done", "failed", "skipped") and turn.notion.status in ("pending", "retry_wait"):
        if hol_blocked and not turn.notion.turn_block_id:
            return False
        return True
    return False


def _has_remaining_work(paths: HubPaths) -> bool:
    blocked_groups: set[tuple[str, str, str, str]] = set()
    for _, turn in _load_ordered_turns(paths):
        gkey = _hol_group_key(turn)
        is_blocked = gkey is not None and gkey in blocked_groups
        if _needs_work(turn, hol_blocked=is_blocked):
            return True
        if gkey is not None and _blocks_subsequent_notion(turn):
            blocked_groups.add(gkey)
    return False


def _process_single_turn(
    path: Path,
    turn: TurnRecord,
    cfg: HubConfig,
    paths: HubPaths,
    *,
    summarize_fn: SummarizeFn,
    client: NotionClient,
    ref_now: datetime,
    all_turns: list[TurnRecord] | None = None,
    hol_blocked: bool = False,
    sleep_fn: SleepFn = time.sleep,
) -> tuple[bool, str]:
    """Process summary + Notion sync for one turn. Returns (changed, outcome)."""
    changed = False
    ds_id = turn.notion_target.data_source_id
    map_key = f"{ds_id}:{turn.agent}:{turn.session_id}" if ds_id and turn.session_id else ""
    session_entry = get_session_entry(paths, map_key) if map_key else None
    if session_entry is None and ds_id and turn.session_id:
        cached_schema = get_cached_data_source_schema(paths, ds_id)
        legacy_db_id = str((cached_schema or {}).get("database_id", "")).strip()
        if legacy_db_id:
            session_entry = get_session_entry(paths, f"{legacy_db_id}:{turn.agent}:{turn.session_id}")
    current_title = str((session_entry or {}).get("title", "")).strip()

    # Step 1: Summary stage
    if not cfg.summary.get("enabled", True) and turn.summary.status in ("pending", "retry_wait"):
        turn.summary.status = "skipped"
        changed = True
    elif turn.summary.status in ("pending", "retry_wait"):
        sum_agent = str(cfg.summary.get("agent", DEFAULT_SUMMARY_AGENT) or DEFAULT_SUMMARY_AGENT).strip().lower()
        sum_model = str(cfg.summary.get("model", "") or "").strip()
        sum_effort = str(cfg.summary.get("effort", "") or "").strip().lower()
        try:
            res = summarize_fn(turn, cfg, current_title)
            turn.summary.status = "done"
            turn.summary.agent = res.agent or sum_agent
            turn.summary.model = res.model if res.model else sum_model
            turn.summary.effort = res.effort if res.effort else sum_effort
            turn.summary.title = res.title
            turn.summary.turn = res.turn
            turn.summary.decisions = res.decisions
            turn.summary.handoff = res.handoff
            if res.agy_conversation_id:
                turn.summary.agy_conversation_id = res.agy_conversation_id
            turn.summary.error = ""
            changed = True
        except Exception as exc:
            turn.summary.status = "failed"
            turn.summary.agent = sum_agent
            turn.summary.model = sum_model
            turn.summary.effort = sum_effort
            turn.summary.error = str(exc)[:300]
            changed = True

    if changed:
        update_turn(path, turn)

    # Step 2: Notion upload stage
    if turn.notion.status not in ("pending", "retry_wait"):
        return changed, "already_done"
    if hol_blocked and not turn.notion.turn_block_id:
        return changed, "hol_waiting"

    if turn.notion_target.source == "none":
        turn.notion.status = "local_only"
        turn.notion.last_error = ""
        update_turn(path, turn)
        return True, "local_only"

    if turn.notion_target.source == "error" or not ds_id:
        turn.notion.status = "failed"
        turn.notion.last_error = turn.notion_target.error or "missing Notion data_source_id"
        update_turn(path, turn)
        return True, "notion_error"

    write_agent_prop = bool(cfg.notion.get("write_agent_property", False))
    max_actions_in_log = DEFAULT_MAX_ACTIONS_IN_LOG

    try:
        token = read_token(turn.notion_target.token_path)
    except NotionConfigError as exc:
        turn.notion.status = "failed"
        turn.notion.last_error = str(exc)[:300]
        update_turn(path, turn)
        return True, "notion_error"

    for attempt in range(2):
        try:
            # Case A: Re-summarized recovery overriding a previously synced fallback bullet
            if turn.notion.turn_block_id and turn.summary.status == "done":
                new_bullet_text = f"[{turn.occurred_time or '--:--'}] {turn.summary.turn}"
                blocks = build_turn_blocks(turn, include_date_heading=False, max_actions=max_actions_in_log)
                bullet_children = (blocks[-1].get("bulleted_list_item") or {}).get("children") or []
                # Only append decision/handoff toggles if recovering from fallback (actions toggle may already exist)
                recovery_toggles = [
                    blk
                    for blk in bullet_children
                    if not (
                        blk.get("type") == "toggle"
                        and "🔧" in ((blk.get("toggle") or {}).get("rich_text") or [{}])[0].get("text", {}).get("content", "")
                    )
                ]
                client.update_turn_bullet(turn.notion.turn_block_id, token, new_bullet_text, recovery_toggles or None)
                if session_entry and turn.summary.title and turn.summary.title != session_entry.get("title"):
                    parent_id = str(session_entry.get("parent_id", ""))
                    if parent_id:
                        client.update_page_title(parent_id, token, turn.summary.title)
                    day_id_for_title = str(turn.notion.day_page_id or "").strip()
                    if day_id_for_title:
                        client.update_page_title(day_id_for_title, token, turn.summary.title)
                    if parent_id or day_id_for_title:
                        session_entry["title"] = turn.summary.title
                        session_entry["updated_at"] = ref_now.isoformat(timespec="seconds")
                        update_session_entry(paths, map_key, session_entry)

                turn.notion.status = "synced"
                turn.notion.last_error = ""
                turn.notion.synced_at = ref_now.isoformat(timespec="seconds")
                update_turn(path, turn)
                return True, "synced_patched"

            # Case B: New bullet upload (parent session page -> child day page -> ordered bullet+toggles)
            schema = client.inspect_data_source(ds_id, token, paths=paths)
            if session_entry is None and schema.database_id and turn.session_id:
                session_entry = get_session_entry(paths, f"{schema.database_id}:{turn.agent}:{turn.session_id}")
            entry = dict(session_entry) if session_entry else {
                "parent_id": "",
                "title": "",
                "days": {},
                "last_heading_date": "",
                "updated_at": "",
            }
            desired_title = (
                turn.summary.title
                or entry.get("title")
                or f"[{turn.project}] {turn.occurred_date or ''}".strip()
            )
            title_changed = False
            parent_id = str(entry.get("parent_id", "")).strip()
            if not parent_id:
                try:
                    parent_id = client.create_session_parent(
                        data_source_id=ds_id,
                        token=token,
                        title=desired_title,
                        turn=turn,
                        schema=schema,
                        write_agent_property=write_agent_prop,
                    )
                except NotionError as exc:
                    if exc.status in (400, 404):
                        client.invalidate_schema_cache(paths, ds_id)
                    raise
                entry["parent_id"] = parent_id
                entry["title"] = desired_title
                entry["updated_at"] = ref_now.isoformat(timespec="seconds")
                update_session_entry(paths, map_key, entry)
            elif turn.summary.title and turn.summary.title != entry.get("title"):
                client.update_page_title(parent_id, token, turn.summary.title)
                entry["title"] = turn.summary.title
                entry["updated_at"] = ref_now.isoformat(timespec="seconds")
                update_session_entry(paths, map_key, entry)
                title_changed = True

            days = entry.get("days")
            if not isinstance(days, dict):
                days = {}
            day_key = turn.occurred_date or ref_now.strftime("%Y-%m-%d")
            day_page_id = str(days.get(day_key, "")).strip()
            if not day_page_id:
                day_title = str(entry.get("title") or desired_title)
                try:
                    day_page_id = client.create_day_child(
                        data_source_id=ds_id,
                        token=token,
                        parent_page_id=parent_id,
                        title=day_title,
                        turn=turn,
                        schema=schema,
                        write_agent_property=write_agent_prop,
                    )
                except NotionError as exc:
                    if exc.status in (400, 404):
                        client.invalidate_schema_cache(paths, ds_id)
                    raise
                days[day_key] = day_page_id
                entry["days"] = days
                entry["last_heading_date"] = day_key
                entry["updated_at"] = ref_now.isoformat(timespec="seconds")
                update_session_entry(paths, map_key, entry)
            elif title_changed:
                client.update_page_title(day_page_id, token, str(entry["title"]))

            # Each date already has its own daily child page; never inject redundant heading_3 on out-of-order recovery.
            blocks = build_turn_blocks(turn, include_date_heading=False, max_actions=max_actions_in_log)
            bullet_rich = (blocks[-1].get("bulleted_list_item") or {}).get("rich_text") or []
            expected_bullet_text = str((bullet_rich[0].get("text") or {}).get("content", "")) if bullet_rich else ""

            # Partition synced siblings on the exact same day_page_id to detect delayed/older insertion
            cur_order = _turn_order_key(turn)
            pool = all_turns if all_turns is not None else [t for _, t in _load_ordered_turns(paths)]
            same_page_synced = [
                s
                for s in pool
                if s.turn_key != turn.turn_key
                and s.notion.status == "synced"
                and s.notion.day_page_id == day_page_id
                and s.notion.turn_block_id
            ]
            earlier_synced = sorted((s for s in same_page_synced if _turn_order_key(s) < cur_order), key=_turn_order_key)
            later_synced = sorted((s for s in same_page_synced if _turn_order_key(s) > cur_order), key=_turn_order_key)

            recovered_block_id = ""
            if later_synced:
                # Delayed/older turn recovery: verify remote children (paginated), dedup, then insert at chronological position
                remote_children = client.list_block_children(day_page_id, token)
                if expected_bullet_text:
                    recovered_block_id = client.find_existing_turn_bullet(
                        day_page_id, token, expected_bullet_text, children=remote_children
                    )
                if recovered_block_id:
                    turn_block_id = recovered_block_id
                else:
                    position = _compute_insert_position(remote_children, earlier_synced, later_synced)
                    try:
                        turn_block_id = client.append_turn_children(day_page_id, token, blocks, position=position)
                    except NotionError as exc:
                        if (
                            position is not None
                            and position.get("type") == "after_block"
                            and exc.status in (400, 404, 409)
                        ):
                            # Anchor block may have been deleted/trashed in-flight; re-fetch remote children once.
                            # If day_page_id itself is missing/unshared, list_block_children raises immediately.
                            fresh_children = client.list_block_children(day_page_id, token)
                            dedup_hit = (
                                client.find_existing_turn_bullet(
                                    day_page_id, token, expected_bullet_text, children=fresh_children
                                )
                                if expected_bullet_text
                                else ""
                            )
                            if dedup_hit:
                                turn_block_id = dedup_hit
                            else:
                                retry_pos = _compute_insert_position(fresh_children, earlier_synced, later_synced)
                                if retry_pos != position:
                                    turn_block_id = client.append_turn_children(
                                        day_page_id, token, blocks, position=retry_pos
                                    )
                                else:
                                    raise
                        else:
                            raise
            else:
                # Normal latest turn fast path; probe remote children on in-process or manual retry to prevent duplicates
                check_dedup = bool(turn.notion.last_error) or attempt > 0
                if check_dedup and expected_bullet_text:
                    recovered_block_id = client.find_existing_turn_bullet(day_page_id, token, expected_bullet_text)

                if recovered_block_id:
                    turn_block_id = recovered_block_id
                else:
                    turn_block_id = client.append_turn_children(day_page_id, token, blocks)

            entry["last_heading_date"] = day_key
            entry["updated_at"] = ref_now.isoformat(timespec="seconds")
            update_session_entry(paths, map_key, entry)

            turn.notion.parent_page_id = parent_id
            turn.notion.day_page_id = day_page_id
            turn.notion.turn_block_id = turn_block_id
            turn.notion.status = "synced"
            turn.notion.last_error = ""
            turn.notion.synced_at = ref_now.isoformat(timespec="seconds")
            update_turn(path, turn)
            return True, "synced"

        except Exception as exc:
            delay = _transient_retry_delay(exc) if attempt == 0 else None
            if delay is not None:
                sleep_fn(delay)
                if map_key:
                    session_entry = get_session_entry(paths, map_key) or session_entry
                continue
            turn.notion.status = "failed"
            turn.notion.last_error = str(exc)[:300]
            update_turn(path, turn)
            return True, "notion_error"

    return changed, "notion_error"


def run_worker(
    paths: HubPaths,
    *,
    cfg: HubConfig | None = None,
    summarize_fn: SummarizeFn | None = None,
    notion_client: NotionClient | None = None,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: SleepFn = time.sleep,
) -> dict[str, int]:
    """Drain pending turns under worker.lock, then perform a post-unlock rescan loop."""
    eff_cfg = cfg or load_config(paths)
    eff_sum = summarize_fn or _default_summarize
    eff_client = notion_client or NotionClient(
        timeout_sec=int(eff_cfg.notion.get("timeout_sec", 30)),
    )

    stats = {"processed": 0, "synced": 0, "local_only": 0, "failed": 0}
    max_rounds = 5
    for _ in range(max_rounds):
        try:
            with file_lock(paths.worker_lock_file, blocking=False) as lock_fd:
                try:
                    os.ftruncate(lock_fd, 0)
                    os.lseek(lock_fd, 0, os.SEEK_SET)
                    os.write(lock_fd, f"{os.getpid()}\n".encode("ascii"))
                except OSError:
                    pass

                while True:
                    ref_now = _now(now_fn)
                    ordered = _load_ordered_turns(paths)
                    all_turns = [t for _, t in ordered]
                    blocked_groups: set[tuple[str, str, str, str]] = set()
                    did_any = False
                    for idx, (path, turn) in enumerate(ordered):
                        gkey = _hol_group_key(turn)
                        is_blocked = gkey is not None and gkey in blocked_groups
                        if not _needs_work(turn, hol_blocked=is_blocked):
                            if gkey is not None and _blocks_subsequent_notion(turn):
                                blocked_groups.add(gkey)
                            continue
                        did_any = True
                        _, outcome = _process_single_turn(
                            path,
                            turn,
                            eff_cfg,
                            paths,
                            summarize_fn=eff_sum,
                            client=eff_client,
                            ref_now=ref_now,
                            all_turns=all_turns,
                            hol_blocked=is_blocked,
                            sleep_fn=sleep_fn,
                        )
                        all_turns[idx] = turn
                        if gkey is not None and _blocks_subsequent_notion(turn):
                            blocked_groups.add(gkey)
                        stats["processed"] += 1
                        if outcome in ("synced", "synced_patched"):
                            stats["synced"] += 1
                        elif outcome == "local_only":
                            stats["local_only"] += 1
                        elif outcome == "notion_error":
                            stats["failed"] += 1
                    if not did_any:
                        break
        except LockBusyError:
            # Active worker is running and will rescan after releasing the lock
            return stats

        # Post-unlock rescan: catch any turn saved right around lock release
        if not _has_remaining_work(paths):
            break
    return stats


def sync_turns(
    paths: HubPaths,
    *,
    dry_run: bool = False,
    cfg: HubConfig | None = None,
    summarize_fn: SummarizeFn | None = None,
    notion_client: NotionClient | None = None,
    now_fn: Callable[[], datetime] | None = None,
    home_dir: Path | None = None,
    sleep_fn: SleepFn = time.sleep,
) -> dict[str, Any]:
    """Re-resolve current config and retry all pending/failed turns (excluding intentional local_only)."""
    eff_cfg = cfg or load_config(paths)
    candidates: list[str] = []

    for path, turn in _load_ordered_turns(paths):
        # Skip intentionally local-only turns (source="none" with no error)
        if turn.notion.status == "local_only" and turn.notion_target.source == "none" and not turn.notion.last_error:
            continue
        # Skip completely finished turns
        if turn.notion.status == "synced" and turn.summary.status in ("done", "skipped"):
            continue

        modified = False

        # Refresh target against current .notion-logger.json / allowlist for un-synced turns
        if turn.notion.status != "synced":
            res = resolve_target(turn.cwd, eff_cfg, paths, home_dir=home_dir)
            if res.allowed:
                turn.project_root = res.project_root
                turn.project = res.project_name
                turn.notion_target = res.notion_target
                modified = True
                if res.notion_target.source == "none":
                    turn.notion.status = "local_only"
                    turn.notion.last_error = ""
                    if not dry_run:
                        update_turn(path, turn)
                    continue

        if turn.summary.status in ("failed", "retry_wait"):
            turn.summary.status = "pending"
            turn.summary.error = ""
            # If a fallback bullet was synced to Notion, mark notion pending while keeping turn_block_id for PATCH
            if turn.notion.status == "synced" and turn.notion.turn_block_id:
                turn.notion.status = "pending"
            modified = True

        if turn.notion.status in ("failed", "retry_wait", "local_only"):
            turn.notion.status = "pending"
            modified = True

        if turn.summary.status == "pending" or turn.notion.status == "pending":
            candidates.append(turn.turn_key)

        if modified and not dry_run:
            update_turn(path, turn)

    if dry_run:
        return {
            "dry_run": True,
            "candidates": len(candidates),
            "turn_keys": candidates,
        }

    stats = run_worker(
        paths,
        cfg=eff_cfg,
        summarize_fn=summarize_fn,
        notion_client=notion_client,
        now_fn=now_fn,
        sleep_fn=sleep_fn,
    )
    stats["dry_run"] = False
    return stats
