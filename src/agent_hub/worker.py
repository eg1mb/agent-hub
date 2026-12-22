"""Single background worker, post-unlock rescan, retry/backoff, and hub sync."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .config import load_config, resolve_target
from .models import DEFAULT_RETRY_BACKOFF_SEC, HubConfig, TurnRecord
from .notion_client import (
    NotionClient,
    NotionConfigError,
    NotionError,
    NotionRateLimitError,
    build_turn_blocks,
    read_token,
)
from .paths import HubPaths
from .platform_compat import LockBusyError, file_lock
from .store import (
    get_session_entry,
    iter_turn_files,
    read_turn,
    update_session_entry,
    update_turn,
)
from .summarizer import SummarizerError, SummaryResult, summarize_turn

SummarizeFn = Callable[[TurnRecord, HubConfig, str], SummaryResult]


def _now(now_fn: Callable[[], datetime] | None = None) -> datetime:
    if now_fn is not None:
        return now_fn()
    return datetime.now().astimezone()


def _is_due(next_retry_at: str, ref_now: datetime, *, ignore_backoff: bool) -> bool:
    if ignore_backoff or not next_retry_at:
        return True
    try:
        target = datetime.fromisoformat(next_retry_at)
        if target.tzinfo is None:
            target = target.replace(tzinfo=ref_now.tzinfo)
        return ref_now >= target
    except ValueError:
        return True


def _backoff_timestamp(backoff_list: list[int], retry_count: int, ref_now: datetime) -> str:
    delays = backoff_list or DEFAULT_RETRY_BACKOFF_SEC
    idx = min(max(retry_count - 1, 0), len(delays) - 1)
    sec = int(delays[idx])
    return (ref_now + timedelta(seconds=sec)).isoformat(timespec="seconds")


def _default_summarize(turn: TurnRecord, cfg: HubConfig, current_title: str) -> SummaryResult:
    return summarize_turn(turn, cfg, current_title=current_title)


def _needs_work(turn: TurnRecord, ref_now: datetime, *, ignore_backoff: bool) -> bool:
    if turn.summary.status in ("pending", "retry_wait") and _is_due(
        turn.summary.next_retry_at, ref_now, ignore_backoff=ignore_backoff
    ):
        return True
    if turn.summary.status in ("done", "failed", "skipped") and turn.notion.status in ("pending", "retry_wait"):
        if _is_due(turn.notion.next_retry_at, ref_now, ignore_backoff=ignore_backoff):
            return True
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
    ignore_backoff: bool,
) -> tuple[bool, str]:
    """Process summary + Notion sync for one turn. Returns (changed, outcome)."""
    changed = False
    db_id = turn.notion_target.database_id
    map_key = f"{db_id}:{turn.agent}:{turn.session_id}" if db_id and turn.session_id else ""
    session_entry = get_session_entry(paths, map_key) if map_key else None
    current_title = str((session_entry or {}).get("title", "")).strip()

    # Step 1: Summary stage
    if not cfg.summary.get("enabled", True) and turn.summary.status in ("pending", "retry_wait"):
        turn.summary.status = "skipped"
        changed = True
    elif turn.summary.status in ("pending", "retry_wait") and _is_due(
        turn.summary.next_retry_at, ref_now, ignore_backoff=ignore_backoff
    ):
        sum_retries_max = int(cfg.summary.get("max_retries", 5))
        backoff = [int(x) for x in cfg.summary.get("retry_backoff_sec", DEFAULT_RETRY_BACKOFF_SEC)]
        try:
            res = summarize_fn(turn, cfg, current_title)
            turn.summary.status = "done"
            turn.summary.title = res.title
            turn.summary.turn = res.turn
            turn.summary.decisions = res.decisions
            turn.summary.handoff = res.handoff
            if res.agy_conversation_id:
                turn.summary.agy_conversation_id = res.agy_conversation_id
            turn.summary.next_retry_at = ""
            turn.summary.error = ""
            changed = True
        except Exception as exc:
            turn.summary.retry_count += 1
            turn.summary.error = str(exc)[:300]
            if turn.summary.retry_count >= sum_retries_max:
                turn.summary.status = "failed"
                turn.summary.next_retry_at = ""
            else:
                turn.summary.status = "retry_wait"
                turn.summary.next_retry_at = _backoff_timestamp(backoff, turn.summary.retry_count, ref_now)
            changed = True

    if changed:
        update_turn(path, turn)

    # Do not upload to Notion while summary is still waiting for retry
    if turn.summary.status in ("pending", "retry_wait"):
        return changed, "summary_waiting"

    # Step 2: Notion upload stage
    if turn.notion.status not in ("pending", "retry_wait"):
        return changed, "already_done"
    if not _is_due(turn.notion.next_retry_at, ref_now, ignore_backoff=ignore_backoff):
        return changed, "notion_backoff"

    if turn.notion_target.source in ("none", "error") or not db_id:
        turn.notion.status = "local_only"
        turn.notion.last_error = turn.notion_target.error or ""
        turn.notion.next_retry_at = ""
        update_turn(path, turn)
        return True, "local_only"

    worker_max_retries = int(cfg.worker.get("max_retries", 5))
    worker_backoff = [int(x) for x in cfg.worker.get("retry_backoff_sec", DEFAULT_RETRY_BACKOFF_SEC)]
    write_agent_prop = bool(cfg.notion.get("write_agent_property", False))
    max_actions_in_log = int(cfg.worker.get("max_actions_in_log", 50))

    try:
        token = read_token(turn.notion_target.token_path)
    except NotionConfigError as exc:
        turn.notion.status = "local_only"
        turn.notion.last_error = str(exc)
        turn.notion.next_retry_at = ""
        update_turn(path, turn)
        return True, "local_only_no_token"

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
            turn.notion.next_retry_at = ""
            turn.notion.synced_at = ref_now.isoformat(timespec="seconds")
            update_turn(path, turn)
            return True, "synced_patched"

        # Case B: Normal append (parent session page -> child day page -> single-request bullet+toggles)
        schema = client.inspect_database(db_id, token, paths=paths)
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
            parent_id = client.create_session_parent(
                database_id=db_id,
                token=token,
                title=desired_title,
                turn=turn,
                schema=schema,
                write_agent_property=write_agent_prop,
            )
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
        created_new_day = False
        if not day_page_id:
            day_title = str(entry.get("title") or desired_title)
            day_page_id = client.create_day_child(
                database_id=db_id,
                token=token,
                parent_page_id=parent_id,
                title=day_title,
                turn=turn,
                schema=schema,
                write_agent_property=write_agent_prop,
            )
            days[day_key] = day_page_id
            entry["days"] = days
            entry["last_heading_date"] = day_key
            entry["updated_at"] = ref_now.isoformat(timespec="seconds")
            update_session_entry(paths, map_key, entry)
            created_new_day = True
        elif title_changed:
            client.update_page_title(day_page_id, token, str(entry["title"]))

        prev_heading_date = str(entry.get("last_heading_date", ""))
        include_heading = (not created_new_day) and bool(prev_heading_date) and prev_heading_date != day_key
        blocks = build_turn_blocks(turn, include_date_heading=include_heading, max_actions=max_actions_in_log)
        bullet_rich = (blocks[-1].get("bulleted_list_item") or {}).get("rich_text") or []
        expected_bullet_text = str((bullet_rich[0].get("text") or {}).get("content", "")) if bullet_rich else ""

        # Dedup safety probe before appending if retrying an uncertain previous upload
        recovered_block_id = ""
        if turn.notion.retry_count > 0 and expected_bullet_text:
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
        turn.notion.next_retry_at = ""
        turn.notion.last_error = ""
        turn.notion.synced_at = ref_now.isoformat(timespec="seconds")
        update_turn(path, turn)
        return True, "synced"

    except NotionRateLimitError as exc:
        turn.notion.retry_count += 1
        turn.notion.last_error = str(exc)
        if turn.notion.retry_count >= worker_max_retries:
            turn.notion.status = "failed"
            turn.notion.next_retry_at = ""
        else:
            turn.notion.status = "retry_wait"
            turn.notion.next_retry_at = (ref_now + timedelta(seconds=exc.retry_after_sec)).isoformat(
                timespec="seconds"
            )
        update_turn(path, turn)
        return True, "rate_limited"
    except (NotionError, Exception) as exc:
        turn.notion.retry_count += 1
        turn.notion.last_error = str(exc)[:300]
        if turn.notion.retry_count >= worker_max_retries:
            turn.notion.status = "failed"
            turn.notion.next_retry_at = ""
        else:
            turn.notion.status = "retry_wait"
            turn.notion.next_retry_at = _backoff_timestamp(worker_backoff, turn.notion.retry_count, ref_now)
        update_turn(path, turn)
        return True, "notion_error"


def run_worker(
    paths: HubPaths,
    *,
    cfg: HubConfig | None = None,
    summarize_fn: SummarizeFn | None = None,
    notion_client: NotionClient | None = None,
    now_fn: Callable[[], datetime] | None = None,
    ignore_backoff: bool = False,
    limit: int | None = None,
) -> dict[str, int]:
    """Drain due turns under worker.lock, then perform a post-unlock rescan loop."""
    eff_cfg = cfg or load_config(paths)
    eff_sum = summarize_fn or _default_summarize
    eff_client = notion_client or NotionClient(
        api_version=str(eff_cfg.notion.get("api_version", "2022-06-28")),
        timeout_sec=int(eff_cfg.notion.get("timeout_sec", 30)),
    )

    stats = {"processed": 0, "synced": 0, "local_only": 0, "retry_wait": 0, "failed": 0}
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
                    if limit is not None and stats["processed"] >= limit:
                        return stats
                    ref_now = _now(now_fn)
                    did_any = False
                    for path in iter_turn_files(paths, reverse=False):
                        if limit is not None and stats["processed"] >= limit:
                            break
                        turn = read_turn(path)
                        if turn is None or not _needs_work(turn, ref_now, ignore_backoff=ignore_backoff):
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
                            ignore_backoff=ignore_backoff,
                        )
                        stats["processed"] += 1
                        if outcome in ("synced", "synced_patched"):
                            stats["synced"] += 1
                        elif outcome.startswith("local_only"):
                            stats["local_only"] += 1
                        elif outcome in ("summary_waiting", "rate_limited", "notion_error"):
                            updated = read_turn(path)
                            if updated and (updated.summary.status == "failed" or updated.notion.status == "failed"):
                                stats["failed"] += 1
                            else:
                                stats["retry_wait"] += 1
                    if not did_any:
                        break
        except LockBusyError:
            # Active worker is running and will rescan after releasing the lock
            return stats

        # Post-unlock rescan: catch any turn saved right around lock release
        ref_now = _now(now_fn)
        remaining = any(
            (t := read_turn(p)) is not None and _needs_work(t, ref_now, ignore_backoff=ignore_backoff)
            for p in iter_turn_files(paths, reverse=False)
        )
        if not remaining:
            break
    return stats


def sync_turns(
    paths: HubPaths,
    *,
    retry_failed: bool = False,
    re_resolve: bool = False,
    limit: int | None = None,
    dry_run: bool = False,
    cfg: HubConfig | None = None,
    summarize_fn: SummarizeFn | None = None,
    notion_client: NotionClient | None = None,
    now_fn: Callable[[], datetime] | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Reset requested turns and drain them synchronously (used by `hub sync`)."""
    eff_cfg = cfg or load_config(paths)
    reset_count = 0
    re_resolved_count = 0
    candidates: list[str] = []

    for path in iter_turn_files(paths, reverse=False):
        turn = read_turn(path)
        if turn is None:
            continue
        modified = False

        if re_resolve and turn.notion.status != "synced":
            res = resolve_target(turn.cwd, eff_cfg, paths, home_dir=home_dir)
            if res.allowed:
                turn.project_root = res.project_root
                turn.project = res.project_name
                turn.notion_target = res.notion_target
                if turn.notion.status == "local_only" and res.notion_target.source in ("repo", "default") and res.notion_target.database_id:
                    turn.notion.status = "pending"
                    turn.notion.last_error = ""
                    turn.notion.next_retry_at = ""
                modified = True
                re_resolved_count += 1

        if retry_failed:
            was_failed_summary = turn.summary.status == "failed"
            if was_failed_summary:
                turn.summary.status = "pending"
                turn.summary.retry_count = 0
                turn.summary.next_retry_at = ""
                turn.summary.error = ""
                # If a fallback bullet was synced to Notion, mark notion pending while keeping turn_block_id for PATCH
                if turn.notion.status == "synced" and turn.notion.turn_block_id:
                    turn.notion.status = "pending"
                    turn.notion.next_retry_at = ""
                modified = True
                reset_count += 1
            if turn.notion.status == "failed":
                turn.notion.status = "pending"
                turn.notion.retry_count = 0
                turn.notion.next_retry_at = ""
                modified = True
                if not was_failed_summary:
                    reset_count += 1

        if turn.summary.status in ("pending", "retry_wait") or turn.notion.status in ("pending", "retry_wait"):
            candidates.append(turn.turn_key)

        if modified and not dry_run:
            update_turn(path, turn)

    if dry_run:
        return {
            "dry_run": True,
            "candidates": len(candidates),
            "turn_keys": candidates[: limit or len(candidates)],
            "re_resolved": re_resolved_count,
            "reset_failed": reset_count,
        }

    stats = run_worker(
        paths,
        cfg=eff_cfg,
        summarize_fn=summarize_fn,
        notion_client=notion_client,
        now_fn=now_fn,
        ignore_backoff=True,
        limit=limit,
    )
    stats["dry_run"] = False
    stats["re_resolved"] = re_resolved_count
    stats["reset_failed"] = reset_count
    return stats
