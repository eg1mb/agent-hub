"""Antigravity CLI (agy) Stop hook stdin & transcript_full.jsonl adapter."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from ..models import AdapterExtract
from .base import format_action, is_recordable_action, sha256_short

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_AUTO_NUDGE_PREFIX = "You did not call any tools and did not finish"


def _resolve_transcript_full(transcript_path: str) -> Path | None:
    if not transcript_path:
        return None
    p = Path(transcript_path)
    if p.name == "transcript.jsonl":
        full_p = p.with_name("transcript_full.jsonl")
        if full_p.is_file():
            return full_p
    return p if p.is_file() else None


def _extract_agy_prompt_text(content: str) -> str:
    match = _USER_REQUEST_RE.search(content or "")
    if match:
        return match.group(1).strip()
    return (content or "").strip()


def _parse_tool_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        # tool_calls[].args in agy may wrap strings in extra quotes from debug dump or plain JSON
        cleaned: dict[str, Any] = {}
        for k, v in raw.items():
            if isinstance(v, str) and len(v) >= 2 and v.startswith('"') and v.endswith('"'):
                try:
                    cleaned[k] = json.loads(v)
                    continue
                except Exception:
                    pass
            cleaned[k] = v
        return cleaned
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def extract_agy(
    stdin_data: dict[str, Any],
    *,
    last_action_cursor: int = 0,
    subagent_policy: str = "skip",
    non_interactive_policy: str = "skip",
) -> AdapterExtract:
    """Parse Antigravity CLI Stop hook payload and transcript_full.jsonl."""
    conv_id = str(stdin_data.get("conversationId", "")).strip()
    root_conv_id = str(stdin_data.get("rootConversationId", "")).strip()
    is_sub = bool(conv_id and root_conv_id and root_conv_id != conv_id)
    if is_sub and subagent_policy == "skip":
        return AdapterExtract(
            skip=True,
            skip_reason="subagent",
            agent="agy",
            session_id=conv_id,
            is_subagent=True,
            agent_meta={"root_conversation_id": root_conv_id},
        )

    cwd = str(stdin_data.get("cwd", "") or "").strip()
    if not cwd and isinstance(stdin_data.get("workspacePaths"), list) and stdin_data["workspacePaths"]:
        cwd = str(stdin_data["workspacePaths"][0] or "").strip()
    if not cwd:
        cwd = os.getcwd()

    stdin_prompt = str(stdin_data.get("lastUserInput", "") or "").strip()
    fully_idle_raw = stdin_data.get("fullyIdle")
    fully_idle = bool(fully_idle_raw) if isinstance(fully_idle_raw, bool) else None
    termination_reason = str(stdin_data.get("terminationReason", "") or "").strip()

    transcript_raw = str(stdin_data.get("transcriptPath", "")).strip()
    full_path = _resolve_transcript_full(transcript_raw)

    steps: list[dict[str, Any]] = []
    if full_path is not None:
        with open(full_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw_line = line.strip()
                if not raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    steps.append(obj)

    # Find last genuine USER_EXPLICIT turn boundary (filtering out auto-nudge prompts)
    last_user_idx = -1
    last_user_step_index: int | None = None
    last_user_prompt = ""

    for pos, step in enumerate(steps):
        if step.get("type") == "USER_INPUT" and step.get("source") == "USER_EXPLICIT":
            text = _extract_agy_prompt_text(str(step.get("content", "")))
            if not text or text.startswith(_AUTO_NUDGE_PREFIX):
                continue
            last_user_idx = pos
            last_user_prompt = text
            si = step.get("step_index")
            if isinstance(si, int):
                last_user_step_index = si

    turn_steps = steps[last_user_idx + 1 :] if last_user_idx >= 0 else steps

    last_planner_content = ""
    last_planner_step_index: int | None = None
    incremental_actions: list[str] = []
    highest_step = last_action_cursor

    for idx_in_turn, step in enumerate(turn_steps):
        stype = step.get("type")
        if stype != "PLANNER_RESPONSE":
            continue
        si = step.get("step_index")
        step_num = si if isinstance(si, int) else (idx_in_turn + 1)
        if step_num > highest_step:
            highest_step = step_num

        content = str(step.get("content", "") or "").strip()
        if content:
            last_planner_content = content
            if isinstance(si, int):
                last_planner_step_index = si

        # Only extract actions newer than last_action_cursor for 2nd Stop incremental safety
        if step_num <= last_action_cursor:
            continue
        tool_calls = step.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name", ""))
                targs = _parse_tool_args(tc.get("args"))
                if is_recordable_action(tname, targs):
                    incremental_actions.append(format_action(tname, targs))

    prompt = last_user_prompt or stdin_prompt
    response = last_planner_content

    if not prompt and not response and not incremental_actions:
        return AdapterExtract(skip=True, skip_reason="empty_turn", agent="agy", session_id=conv_id)

    turn_id = (
        str(last_user_step_index)
        if last_user_step_index is not None
        else sha256_short(prompt or f"{conv_id}:{last_user_idx}")
    )
    response_id = (
        str(last_planner_step_index)
        if last_planner_step_index is not None
        else sha256_short(response or "\n".join(incremental_actions) or "empty")
    )

    agent_meta: dict[str, Any] = {"root_conversation_id": root_conv_id or conv_id}
    if fully_idle is not None:
        agent_meta["fully_idle"] = fully_idle
    if termination_reason:
        agent_meta["termination_reason"] = termination_reason

    return AdapterExtract(
        skip=False,
        agent="agy",
        session_id=conv_id,
        turn_id=turn_id,
        response_id=response_id,
        is_subagent=is_sub,
        is_non_interactive=False,  # official -p field absent; controlled via allowlist + AGENT_HUB_SKIP=1
        cwd=cwd,
        prompt=prompt,
        response=response,
        actions=incremental_actions,
        new_action_cursor=highest_step,
        transcript_path=str(full_path) if full_path else transcript_raw,
        agent_meta=agent_meta,
    )
