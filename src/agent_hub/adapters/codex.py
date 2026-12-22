"""OpenAI Codex Stop hook stdin & rollout JSONL adapter (Codex 0.178+ compatible)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from ..models import AdapterExtract
from .base import is_bash_readonly, is_recordable_action, sha256_short

_IGNORED_PROMPT_PREFIXES = (
    "<environment_context>",
    "<external_codex_apps_",
    "<codex_internal_context",
)


def _kind(value: Any) -> str:
    return re.sub(r"[^a-z]", "", str(value or "").lower())


def _extract_codex_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _command_text(command: Any) -> str:
    if isinstance(command, list):
        # CommandExecution.command is commonly [shell, -lc, actual_command]
        if len(command) >= 3 and command[1] in ("-c", "-lc", "/c", "-Command"):
            return str(command[2])
        return " ".join(str(x) for x in command)
    return command if isinstance(command, str) else ""


def _command_actions(command: str) -> list[str]:
    if command and not is_bash_readonly(command):
        return [f"command: {' '.join(command.split())[:200]}"]
    return []


def _patch_actions(patch: Any) -> list[str]:
    if not isinstance(patch, str):
        return []
    return [
        f"apply_patch: {op} {path}"
        for op, path in re.findall(
            r"^\*\*\* (Add File|Update File|Delete File|Move to): (.+)$",
            patch,
            re.M,
        )
    ]


def _call_actions(name: str, arguments: Any) -> list[str]:
    """Convert direct tool call into compact action lines without interpreting JS exec strings."""
    if not name:
        return []
    short = re.split(r"[.:]", name)[-1].lower()
    if short == "apply_patch":
        if isinstance(arguments, str) and arguments.lstrip().startswith("{"):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                pass
        if isinstance(arguments, dict):
            patch_str = arguments.get("patch") or arguments.get("input") or ""
            parsed = _patch_actions(patch_str)
            if parsed:
                return parsed
            path = arguments.get("path") or arguments.get("file_path") or ""
            return [f"apply_patch: {path}"] if path else []
        return _patch_actions(arguments)

    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, TypeError):
            # Free-form code (e.g., Codex 0.178 `exec` JS snippet) is collected from item_completed instead
            return []

    if not isinstance(arguments, dict):
        return []

    if short in ("exec_command", "shell", "shell_command", "local_shell"):
        command = _command_text(arguments.get("cmd", arguments.get("command", "")))
        return _command_actions(command)

    if not is_recordable_action(name, arguments):
        return []

    detail = next(
        (
            str(arguments[k])
            for k in ("path", "file_path", "url", "title", "name", "page_id", "id")
            if isinstance(arguments.get(k), str) and arguments[k].strip()
        ),
        "",
    )
    return [f"{name}: {' '.join(detail.split())[:200]}" if detail else name]


def _completed_actions(item: dict[str, Any]) -> list[str]:
    """Extract real executed actions from event_msg item_completed entries."""
    kind = _kind(item.get("type"))
    if kind == "commandexecution":
        return _command_actions(_command_text(item.get("command")))
    if kind == "filechange":
        actions: list[str] = []
        changes = item.get("changes", [])
        if isinstance(changes, dict):
            changes = [
                {"path": p, **(v if isinstance(v, dict) else {})}
                for p, v in changes.items()
            ]
        for change in changes if isinstance(changes, list) else []:
            if not isinstance(change, dict):
                continue
            path = change.get("path") or change.get("file_path") or ""
            if path:
                op = change.get("kind", "update")
                if isinstance(op, dict):
                    op = op.get("type", "update")
                actions.append(f"apply_patch: {op} {path}")
        return actions
    if kind in ("mcptoolcall", "dynamictoolcall", "toolcall"):
        name = item.get("tool") or item.get("name") or ""
        if isinstance(name, str) and name:
            return _call_actions(name, item.get("arguments", item.get("input", {})))
    # Extension (e.g., web.search) and other non-mutating item types are excluded
    return []


def _is_codex_subagent_meta(payload: dict[str, Any], stdin_data: dict[str, Any]) -> bool:
    if stdin_data.get("agent_id") or stdin_data.get("parent_thread_id"):
        return True
    src = payload.get("source")
    if isinstance(src, dict) and "subagent" in src:
        return True
    if isinstance(src, str) and "subagent" in src.lower():
        return True
    tsrc = payload.get("thread_source")
    if isinstance(tsrc, dict) and "subagent" in tsrc:
        return True
    if isinstance(tsrc, str) and "subagent" in tsrc.lower():
        return True
    return False


def _is_codex_non_interactive_meta(payload: dict[str, Any], stdin_data: dict[str, Any]) -> bool:
    src = payload.get("source")
    if isinstance(src, str) and src.strip().lower() == "exec":
        return True
    orig = payload.get("originator")
    if isinstance(orig, str) and orig.strip().lower() == "codex_exec":
        return True
    if str(stdin_data.get("source", "")).strip().lower() == "exec":
        return True
    return False


def extract_codex(
    stdin_data: dict[str, Any],
    *,
    last_action_cursor: int = 0,
    subagent_policy: str = "skip",
    non_interactive_policy: str = "skip",
) -> AdapterExtract:
    """Parse Codex Stop hook stdin JSON and rollout JSONL."""
    session_id = str(stdin_data.get("session_id", "")).strip()
    cwd = str(stdin_data.get("cwd", "")).strip() or os.getcwd()
    transcript_path = str(stdin_data.get("transcript_path", "")).strip()
    stdin_turn_id = str(stdin_data.get("turn_id", "") or "").strip()
    stdin_response = str(stdin_data.get("last_assistant_message", "") or "").strip()

    session_meta_payload: dict[str, Any] = {}
    turns: dict[str, dict[str, Any]] = {}
    active = ""

    def bucket(tid: str) -> dict[str, Any]:
        return turns.setdefault(
            tid,
            {
                "prompts": [],
                "event_prompts": [],
                "final": "",
                "last": "",
                "actions": [],
                "completed_actions": [],
            },
        )

    def add_prompt(target: list[str], value: Any) -> None:
        text = _extract_codex_text(value).strip()
        if not text or text.startswith(_IGNORED_PROMPT_PREFIXES):
            return
        if text not in target:
            target.append(text)

    if transcript_path and Path(transcript_path).is_file():
        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw_line = line.strip()
                if not raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue

                outer = obj.get("type")
                typ = payload.get("type")

                if outer == "session_meta" and not session_meta_payload:
                    session_meta_payload = payload
                    if not session_id:
                        session_id = str(payload.get("session_id") or payload.get("id") or "").strip()
                    continue

                if (outer == "event_msg" and typ == "task_started") or outer == "turn_context":
                    active = str(payload.get("turn_id") or active)
                    bucket(active)
                    continue

                if outer not in ("event_msg", "response_item"):
                    continue

                tid = str(payload.get("turn_id") or active)
                data = bucket(tid)

                if outer == "response_item":
                    if typ == "message":
                        role = payload.get("role")
                        text = _extract_codex_text(payload.get("content")).strip()
                        if role == "user":
                            add_prompt(data["prompts"], text)
                        elif role == "assistant" and text:
                            data["last"] = text
                            if payload.get("phase") in ("final_answer", "final"):
                                data["final"] = text
                    elif typ in ("function_call", "custom_tool_call"):
                        data["actions"].extend(
                            _call_actions(
                                str(payload.get("name", "")),
                                payload.get("arguments", payload.get("input", "")),
                            )
                        )
                elif typ == "user_message":
                    add_prompt(data["event_prompts"], payload.get("message", ""))
                elif typ == "agent_message":
                    text = str(payload.get("message", "") or "").strip()
                    if text:
                        data["last"] = text
                        if payload.get("phase") in ("final_answer", "final"):
                            data["final"] = text
                elif typ == "task_complete":
                    last_agent_msg = str(payload.get("last_agent_message", "") or "").strip()
                    if last_agent_msg:
                        data["final"] = last_agent_msg
                elif typ == "item_completed":
                    item = payload.get("item")
                    if not isinstance(item, dict):
                        continue
                    kind = _kind(item.get("type"))
                    if kind == "usermessage":
                        add_prompt(data["event_prompts"], item.get("content", []))
                    elif kind == "agentmessage":
                        text = _extract_codex_text(item.get("content")).strip()
                        if text:
                            data["last"] = text
                            if item.get("phase") in ("final_answer", "final"):
                                data["final"] = text
                    else:
                        data["completed_actions"].extend(_completed_actions(item))

    is_sub = _is_codex_subagent_meta(session_meta_payload, stdin_data)
    if is_sub and subagent_policy == "skip":
        return AdapterExtract(skip=True, skip_reason="subagent", agent="codex", is_subagent=True)

    is_non_inter = _is_codex_non_interactive_meta(session_meta_payload, stdin_data)
    if is_non_inter and non_interactive_policy == "skip":
        return AdapterExtract(
            skip=True,
            skip_reason="non_interactive_exec",
            agent="codex",
            is_non_interactive=True,
        )

    selected = (
        turns.get(stdin_turn_id)
        if (stdin_turn_id and stdin_turn_id in turns)
        else turns.get(active)
    )
    if selected is None:
        selected = {"prompts": [], "event_prompts": [], "final": "", "last": "", "actions": [], "completed_actions": []}

    all_turn_actions = list(dict.fromkeys(selected["actions"] + selected["completed_actions"]))
    new_cursor = len(all_turn_actions)
    incremental_actions = (
        all_turn_actions[last_action_cursor:]
        if 0 <= last_action_cursor <= len(all_turn_actions)
        else all_turn_actions
    )

    rollout_prompt = "\n\n".join(selected["prompts"] or selected["event_prompts"])
    rollout_response = selected["final"] or selected["last"]

    prompt = str(stdin_data.get("last_user_message") or rollout_prompt or "").strip()
    response = stdin_response or rollout_response

    if not prompt and not response and not incremental_actions:
        return AdapterExtract(skip=True, skip_reason="empty_turn", agent="codex")

    turn_id = stdin_turn_id or active or sha256_short(prompt or session_id)
    resp_basis = response or "\n".join(incremental_actions) or turn_id
    response_id = sha256_short(resp_basis)

    return AdapterExtract(
        skip=False,
        agent="codex",
        session_id=session_id,
        turn_id=turn_id,
        response_id=response_id,
        is_subagent=is_sub,
        is_non_interactive=is_non_inter,
        cwd=cwd,
        prompt=prompt,
        response=response,
        actions=incremental_actions,
        new_action_cursor=new_cursor,
        transcript_path=transcript_path,
        agent_meta={},
    )
