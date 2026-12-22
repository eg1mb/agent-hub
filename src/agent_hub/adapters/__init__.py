"""Agent transcript/stdin adapters for Claude Code, Codex, and Antigravity CLI."""

from __future__ import annotations

from ..models import AdapterExtract


def extract_turn(
    agent: str,
    stdin_data: dict,
    *,
    last_action_cursor: int = 0,
    subagent_policy: str = "skip",
    non_interactive_policy: str = "skip",
) -> AdapterExtract:
    """Dispatch extraction lazily to the requested agent adapter."""
    if agent == "claude":
        from .claude import extract_claude

        return extract_claude(
            stdin_data,
            last_action_cursor=last_action_cursor,
            subagent_policy=subagent_policy,
            non_interactive_policy=non_interactive_policy,
        )
    if agent == "codex":
        from .codex import extract_codex

        return extract_codex(
            stdin_data,
            last_action_cursor=last_action_cursor,
            subagent_policy=subagent_policy,
            non_interactive_policy=non_interactive_policy,
        )
    if agent == "agy":
        from .agy import extract_agy

        return extract_agy(
            stdin_data,
            last_action_cursor=last_action_cursor,
            subagent_policy=subagent_policy,
            non_interactive_policy=non_interactive_policy,
        )
    raise ValueError(f"unsupported agent: {agent}")
