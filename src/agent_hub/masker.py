"""Secret masking and symmetric head/tail truncation for logs and summaries."""

from __future__ import annotations

import re

REDACTED = "***REDACTED***"

_SECRET_PATTERNS = [
    re.compile(r"\bntn_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bsecret_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-[A-Za-z0-9-]+-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{12,}=*"),
    re.compile(
        r"(?i)\b(api[_-]?key|secret|token|password|passwd|notion_token)\s*([:=])\s*(['\"]?)([^\s'\"]{8,})\3"
    ),
]


def _replace_kv(match: re.Match[str]) -> str:
    if match.lastindex and match.lastindex >= 4:
        return f"{match.group(1)}{match.group(2)}{match.group(3)}{REDACTED}{match.group(3)}"
    if match.group(0).lower().startswith("bearer "):
        return f"Bearer {REDACTED}"
    return REDACTED


def mask_secrets(text: str) -> str:
    """Replace common API tokens, bearer headers, and inline secrets."""
    if not text:
        return text
    result = text
    for pattern in _SECRET_PATTERNS[:-1]:
        if "Bearer" in pattern.pattern:
            result = pattern.sub(f"Bearer {REDACTED}", result)
        else:
            result = pattern.sub(REDACTED, result)
    result = _SECRET_PATTERNS[-1].sub(_replace_kv, result)
    return result


def mask_actions(actions: list[str]) -> list[str]:
    """Mask secrets in action log lines."""
    return [mask_secrets(line) for line in actions]


def truncate_head_tail(text: str, *, head: int = 2000, tail: int = 2000) -> str:
    """Preserve head + tail when response exceeds head+tail so final conclusions remain."""
    if not text:
        return ""
    limit = head + tail
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    marker = f"\n\n... [{omitted} chars omitted] ...\n\n"
    return text[:head] + marker + text[-tail:]


def truncate_prompt(text: str, *, max_chars: int = 3000) -> str:
    """Truncate user prompt text cleanly at max_chars."""
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n... [{len(text) - max_chars} chars truncated]"
