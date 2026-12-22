"""Claude Code Stop hook stdin & transcript adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from ..models import AdapterExtract
from .base import format_action, is_recordable_action, sha256_short


def _is_human_user_message(obj: dict[str, Any]) -> bool:
    """Return True if transcript entry is an actual human message, not a tool_result or meta entry."""
    if obj.get("type") != "user" or obj.get("isMeta") or obj.get("isCompactSummary"):
        return False
    msg = obj.get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return False
    return bool(_extract_user_text(content))


def _extract_user_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                txt = str(block.get("text", "")).strip()
                if txt:
                    parts.append(txt)
        return "\n".join(parts).strip()
    return ""


def _extract_assistant_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                txt = str(block.get("text", "")).strip()
                if txt:
                    parts.append(txt)
        return "\n".join(parts).strip()
    return ""


def extract_claude(
    stdin_data: dict[str, Any],
    *,
    last_action_cursor: int = 0,
    subagent_policy: str = "skip",
    non_interactive_policy: str = "skip",
) -> AdapterExtract:
    """Parse Claude Code Stop hook payload and transcript JSONL."""
    hook_event = str(stdin_data.get("hook_event_name", "")).strip()
    is_sub = (
        hook_event == "SubagentStop"
        or bool(stdin_data.get("agent_id"))
        or bool(stdin_data.get("agent_transcript_path"))
    )
    if is_sub and subagent_policy == "skip":
        return AdapterExtract(skip=True, skip_reason="subagent", agent="claude", is_subagent=True)

    session_id = str(stdin_data.get("session_id", "")).strip()
    cwd = str(stdin_data.get("cwd", "")).strip() or os.getcwd()
    transcript_path = str(stdin_data.get("transcript_path", "")).strip()
    stdin_response = str(stdin_data.get("last_assistant_message", "") or "").strip()
    prompt_id = str(stdin_data.get("prompt_id", "") or "").strip()
    bg_tasks = stdin_data.get("background_tasks")
    bg_count = len(bg_tasks) if isinstance(bg_tasks, list) else 0

    last_entrypoint = str(stdin_data.get("entrypoint", "") or "").strip()
    last_user_prompt = ""
    last_user_uuid = ""
    last_user_line_idx = 0
    transcript_last_assistant = ""

    parsed_lines: list[dict[str, Any]] = []
    if transcript_path and Path(transcript_path).is_file():
        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, start=1):
                raw_line = line.strip()
                if not raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                parsed_lines.append(obj)
                ep = obj.get("entrypoint")
                if isinstance(ep, str) and ep.strip():
                    last_entrypoint = ep.strip()

                typ = obj.get("type")
                if typ == "last-prompt":
                    lp = obj.get("lastPrompt") or obj.get("prompt")
                    if isinstance(lp, str) and lp.strip():
                        last_user_prompt = lp.strip()
                elif _is_human_user_message(obj):
                    msg = obj.get("message") or {}
                    txt = _extract_user_text(msg.get("content"))
                    if txt:
                        last_user_prompt = txt
                        last_user_uuid = str(obj.get("uuid", "")).strip()
                        last_user_line_idx = idx
                elif typ == "assistant":
                    msg = obj.get("message") or {}
                    txt = _extract_assistant_text(msg.get("content"))
                    if txt:
                        transcript_last_assistant = txt

    is_non_interactive = last_entrypoint == "sdk-cli"
    if is_non_interactive and non_interactive_policy == "skip":
        return AdapterExtract(
            skip=True,
            skip_reason="non_interactive_sdk_cli",
            agent="claude",
            is_non_interactive=True,
        )

    prompt = str(stdin_data.get("last_user_message") or last_user_prompt or "").strip()
    response = stdin_response or transcript_last_assistant

    # Collect actions in current turn after last_user_line_idx, deduplicating by incremental cursor
    all_turn_actions: list[str] = []
    # Re-scan lines starting from last_user_line_idx (1-based line number mapped into parsed_lines if matching)
    # Using parsed_lines index reliably avoids gaps on malformed lines:
    start_pos = 0
    for pos, obj in enumerate(parsed_lines):
        if _is_human_user_message(obj):
            start_pos = pos + 1

    for obj in parsed_lines[start_pos:]:
        if obj.get("type") != "assistant":
            continue
        msg = obj.get("message") or {}
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            tname = str(block.get("name", ""))
            targs = block.get("input") if isinstance(block.get("input"), dict) else {}
            if is_recordable_action(tname, targs):
                all_turn_actions.append(format_action(tname, targs))

    new_cursor = len(all_turn_actions)
    incremental_actions = (
        all_turn_actions[last_action_cursor:]
        if 0 <= last_action_cursor <= len(all_turn_actions)
        else all_turn_actions
    )

    if not prompt and not response and not incremental_actions:
        return AdapterExtract(skip=True, skip_reason="empty_turn", agent="claude")

    turn_id = prompt_id or last_user_uuid or sha256_short(prompt or f"{session_id}:{last_user_line_idx}")
    resp_basis = response or "\n".join(incremental_actions) or str(last_user_line_idx)
    response_id = sha256_short(resp_basis)

    return AdapterExtract(
        skip=False,
        agent="claude",
        session_id=session_id,
        turn_id=turn_id,
        response_id=response_id,
        is_subagent=is_sub,
        is_non_interactive=is_non_interactive,
        cwd=cwd,
        prompt=prompt,
        response=response,
        actions=incremental_actions,
        new_action_cursor=new_cursor,
        transcript_path=transcript_path,
        agent_meta={"background_tasks_count": bg_count},
    )
