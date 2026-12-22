"""Shared tool-filtering rules and helpers across all agent adapters."""

from __future__ import annotations

import hashlib
import re
import shlex
from typing import Any

# Read/explore/orchestration-only tools (always excluded)
READONLY_TOOLS: frozenset[str] = frozenset({
    "read",
    "notebookread",
    "glob",
    "grep",
    "find",
    "ls",
    "webfetch",
    "websearch",
    "todoread",
    "todowrite",
    "task",
    "agent",
    "askuserquestion",
    "skill",
    "read_file",
    "search_web",
    "read_url",
    "list_resources",
    "read_resource",
    "update_steps",
    "enter_plan_mode",
    "exit_plan_mode",
    "ask_question",
    "finish",
    "update_plan",
    "view_image",
    "list_mcp_resources",
    "list_mcp_resource_templates",
    "read_mcp_resource",
    # Conversation/task orchestration tools (not system mutations)
    "send_message_to_user_async",
    "sendmessage",
    "pushnotification",
    "taskcreate",
    "taskupdate",
})

# File-mutating tools (always recorded)
FILE_MUTATING_TOOLS: frozenset[str] = frozenset({
    "edit",
    "write",
    "multiedit",
    "notebookedit",
    "write_file",
    "edit_file",
    "apply_patch",
    "create_file",
    "delete_file",
    "replace_file_content",
})

SHELL_TOOL_NAMES: frozenset[str] = frozenset({
    "bash",
    "shell",
    "exec_command",
    "shell_command",
    "local_shell",
    "run_command",
})

# Original 21 mutating verbs + 11 external/git/state verbs = 32
MUTATING_VERBS: frozenset[str] = frozenset({
    # Original 21
    "create",
    "save",
    "update",
    "delete",
    "insert",
    "write",
    "append",
    "remove",
    "move",
    "rename",
    "patch",
    "upload",
    "put",
    "post",
    "set",
    "add",
    "edit",
    "apply",
    "register",
    "unregister",
    "duplicate",
    # Added 11
    "send",
    "publish",
    "merge",
    "commit",
    "push",
    "deploy",
    "close",
    "archive",
    "reset",
    "submit",
    "share",
})

# Read/parse-only shell commands (matches legacy notion_logger.py; `curl` excluded so `curl -o` records)
READONLY_BASH: frozenset[str] = frozenset({
    "grep",
    "rg",
    "egrep",
    "fgrep",
    "ag",
    "ls",
    "cat",
    "bat",
    "head",
    "tail",
    "less",
    "more",
    "find",
    "fd",
    "pwd",
    "which",
    "whereis",
    "type",
    "echo",
    "printf",
    "wc",
    "sort",
    "uniq",
    "diff",
    "cmp",
    "file",
    "stat",
    "du",
    "df",
    "ps",
    "env",
    "printenv",
    "date",
    "tree",
    "jq",
    "yq",
    "cut",
    "tr",
    "column",
    "basename",
    "dirname",
    "realpath",
    "readlink",
    "test",
    "man",
    "cloc",
    "tac",
    "nl",
    "awk",
    "sed",
    "xxd",
    "od",
    "comm",
    "true",
    "false",
    # Neutral directory navigation
    "cd",
    "pushd",
    "popd",
})

READONLY_GIT_SUB: frozenset[str] = frozenset({
    "status",
    "log",
    "diff",
    "show",
    "ls-files",
    "blame",
    "rev-parse",
    "remote",
    "describe",
    "shortlog",
    "reflog",
    "cat-file",
    "grep",
    "branch",
    "tag",
    "config",
    "stash",
})

# Verification/build runners that do not mutate project source/state
READONLY_EXEC: frozenset[str] = frozenset({"pytest", "py.test", "make", "gmake"})
READONLY_PY_MODULES: frozenset[str] = frozenset({"pytest", "py_compile", "unittest"})

RUN_WRAPPERS: frozenset[str] = frozenset({
    "uv",
    "uvx",
    "poetry",
    "pdm",
    "hatch",
    "pipenv",
    "rye",
    "time",
    "nice",
    "sudo",
    "env",
    "command",
})

_FIND_MUTATING_FLAGS: frozenset[str] = frozenset({
    "-delete",
    "-exec",
    "-execdir",
    "-ok",
    "-okdir",
    "-fprint",
    "-fprintf",
    "-fls",
    "-fprint0",
})

_CAMEL_BOUNDARY_RE = re.compile(
    r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])"
)


def sha256_short(text: str, length: int = 16) -> str:
    """Return lowercase SHA-256 hex digest truncated to length characters."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def split_tool_name_words(name: str) -> list[str]:
    """Split tool name on explicit boundaries only (delimiters, camelCase/PascalCase, acronyms, alpha<->digit).

    Does NOT split unbroken lowercase compounds like 'createissue'.
    """
    words: list[str] = []
    for chunk in re.split(r"[^A-Za-z0-9]+", name or ""):
        if not chunk:
            continue
        for part in _CAMEL_BOUNDARY_RE.split(chunk):
            if part:
                words.append(part.lower())
    return words


def has_mutating_verb(name: str) -> bool:
    """Return True if any split boundary word of tool name is in MUTATING_VERBS."""
    return bool(set(split_tool_name_words(name)) & MUTATING_VERBS)


def _strip_quotes_for_shell_scan(cmd: str) -> tuple[bool, list[str]]:
    """Inspect shell syntax for file redirection/command substitution and split segments outside quotes."""
    has_write = False
    segments: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)

    while i < n:
        ch = cmd[i]
        if in_single:
            cur.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue

        if ch == "\\":
            cur.append(ch)
            if i + 1 < n:
                cur.append(cmd[i + 1])
                i += 2
            else:
                i += 1
            continue

        if ch == '"' and not in_single:
            in_double = not in_double
            cur.append(ch)
            i += 1
            continue

        if ch == "'" and not in_double:
            in_single = True
            cur.append(ch)
            i += 1
            continue

        # Command substitution outside single quotes (unquoted or inside double quotes)
        if ch == "`" or (ch == "$" and i + 1 < n and cmd[i + 1] == "("):
            has_write = True

        if not in_double:
            # Check output redirection outside quotes: `>` or `>>` not followed by `&`
            if ch == ">":
                j = i + 1
                if j < n and cmd[j] == ">":
                    j += 1
                is_fd_dup = j < n and cmd[j] == "&"
                if not is_fd_dup:
                    tail = cmd[j:].lstrip()
                    if not tail.startswith("/dev/null"):
                        has_write = True
                cur.append(cmd[i:j])
                i = j
                continue

            # Split on ||, &&, |, ;, and newlines outside quotes
            if cmd.startswith("||", i) or cmd.startswith("&&", i):
                seg = "".join(cur).strip()
                if seg:
                    segments.append(seg)
                cur = []
                i += 2
                continue
            if ch in ("|", ";", "\n", "\r"):
                seg = "".join(cur).strip()
                if seg:
                    segments.append(seg)
                cur = []
                i += 1
                continue

        cur.append(ch)
        i += 1

    last_seg = "".join(cur).strip()
    if last_seg:
        segments.append(last_seg)

    return has_write, segments


def _segment_is_readonly(seg: str) -> bool:
    """Return True if a single pipeline/chain shell segment is read-only or verification-only."""
    try:
        toks = shlex.split(seg)
    except ValueError:
        toks = seg.split()

    i = 0
    while i < len(toks):
        t = toks[i]
        # Strip trailing redirections already checked globally (e.g., 2>&1, 2>/dev/null)
        if "=" in t and not t.startswith("-"):
            i += 1
            continue
        base_t = t.rsplit("/", 1)[-1]
        if base_t in RUN_WRAPPERS:
            i += 1
            if i < len(toks) and toks[i] == "run":
                i += 1
            continue
        break

    rest = toks[i:]
    if not rest:
        return True

    cmd = rest[0].rsplit("/", 1)[-1]
    args = rest[1:]

    if cmd == "git":
        # Skip global options like `-C <path>`, `--git-dir <dir>`, `-c k=v`
        g_idx = 0
        while g_idx < len(args) and args[g_idx].startswith("-"):
            opt = args[g_idx]
            g_idx += 1
            if opt in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") and g_idx < len(args):
                g_idx += 1
        if g_idx >= len(args):
            return True
        sub = args[g_idx]
        if sub not in READONLY_GIT_SUB:
            return False
        sub_args = args[g_idx + 1 :]
        if sub == "stash":
            return not sub_args or sub_args[0] in ("list", "show")
        if sub == "branch":
            return not any(a in ("-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy") for a in sub_args)
        if sub == "remote":
            return not sub_args or sub_args[0] in ("-v", "--verbose", "show", "get-url")
        if sub == "config":
            return any(a in ("--get", "--get-all", "--list", "-l", "--show-origin") for a in sub_args)
        return True

    if cmd == "sed":
        return not any(t == "-i" or t.startswith("-i") or t.startswith("--in-place") for t in args)

    if cmd == "find":
        return not any(t in _FIND_MUTATING_FLAGS for t in args)

    if cmd in READONLY_EXEC:
        return True

    if re.fullmatch(r"(?:python(?:\d+(?:\.\d+)?)?|py)", cmd):
        if "-m" in args:
            mi = args.index("-m")
            if mi + 1 < len(args) and args[mi + 1] in READONLY_PY_MODULES:
                return True
        return False

    if cmd == "rex":
        return bool(args) and args[0] in ("capture", "list", "status", "version", "help")

    return cmd in READONLY_BASH


def is_bash_readonly(cmd: str) -> bool:
    """Return True if a shell command only performs read/inspect/verification actions."""
    text = (cmd or "").strip()
    if not text:
        return True
    has_write, segments = _strip_quotes_for_shell_scan(text)
    if has_write:
        return False
    if not segments:
        return True
    return all(_segment_is_readonly(seg) for seg in segments)


def is_recordable_action(tool_name: str, args: dict[str, Any] | None = None) -> bool:
    """Return True only when the tool caused a filesystem, shell, or state mutation.

    Unknown tools default to False unless split words contain a verb in MUTATING_VERBS.
    """
    eff_args = args or {}
    lower = (tool_name or "").strip().lower()
    if not lower:
        return False

    if lower in FILE_MUTATING_TOOLS:
        return True
    if lower in READONLY_TOOLS:
        return False
    if lower in SHELL_TOOL_NAMES:
        cmd = str(
            eff_args.get("command")
            or eff_args.get("CommandLine")
            or eff_args.get("cmd")
            or ""
        )
        return not is_bash_readonly(cmd)

    if lower == "call_mcp_tool":
        mcp_tool = str(eff_args.get("ToolName") or "")
        return has_mutating_verb(mcp_tool) if mcp_tool else False

    # Unknown / MCP tools: default EXCLUDE unless a boundary word matches MUTATING_VERBS
    return has_mutating_verb(tool_name)


def format_action(tool_name: str, args: dict[str, Any] | None = None) -> str:
    """Format a compact one-line representation of a mutating tool call."""
    eff_args = args or {}
    lower = (tool_name or "").strip().lower()
    if lower in FILE_MUTATING_TOOLS:
        path = (
            eff_args.get("file_path")
            or eff_args.get("Path")
            or eff_args.get("path")
            or eff_args.get("target_file")
            or ""
        )
        return f"{tool_name}: {path}" if path else tool_name

    if lower in SHELL_TOOL_NAMES:
        cmd = " ".join(
            str(
                eff_args.get("command")
                or eff_args.get("CommandLine")
                or eff_args.get("cmd")
                or ""
            ).split()
        )
        if len(cmd) > 200:
            cmd = cmd[:197] + "..."
        return f"cmd: {cmd}" if cmd else tool_name

    if lower == "call_mcp_tool":
        mcp_name = str(eff_args.get("ToolName") or tool_name)
        mcp_args = eff_args.get("Arguments") if isinstance(eff_args.get("Arguments"), dict) else {}
        detail = next(
            (
                " ".join(str(mcp_args[k]).split())[:200]
                for k in ("path", "file_path", "url", "title", "name", "page_id", "id")
                if isinstance(mcp_args.get(k), str) and mcp_args[k].strip()
            ),
            "",
        )
        return f"{mcp_name}: {detail}" if detail else mcp_name

    detail = next(
        (
            " ".join(str(eff_args[k]).split())[:200]
            for k in ("path", "file_path", "url", "title", "name", "page_id", "id")
            if isinstance(eff_args.get(k), str) and eff_args[k].strip()
        ),
        "",
    )
    return f"{tool_name}: {detail}" if detail else tool_name
