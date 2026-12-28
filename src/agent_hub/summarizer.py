"""Isolated multi-agent (agy / claude / codex) structured summarizer with prompt-injection guards."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .models import (
    DEFAULT_SUMMARY_AGENT,
    DEFAULT_SUMMARY_TIMEOUT_SEC,
    SUPPORTED_SUMMARY_AGENTS,
    HubConfig,
    TurnRecord,
)
from .platform_compat import find_executable
from .prompts import build_summary_prompt

SUMMARY_DENY_RULES: list[str] = [
    "command(*)",
    "write_file(*)",
    "read_file(*)",
    "read_url(*)",
    "execute_url(*)",
    "mcp(*)",
]

SUMMARY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "turn", "decisions", "handoff"],
    "properties": {
        "title": {"type": "string", "description": "세션 전체를 아우르는 15자 내외 한국어 제목"},
        "turn": {"type": "string", "description": "이번 턴의 의도·역할·효과 중심 한국어 1~2문장 요약"},
        "decisions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "확정된 기술적·설계적 결정 사항 목록 (없으면 빈 배열)",
        },
        "handoff": {"type": "string", "description": "다음 작업 에이전트/세션을 위한 인계 메모"},
    },
}

_EFFORT_RE = re.compile(r"^[a-z0-9_-]+$")


class SummarizerError(RuntimeError):
    """Raised when summarization fails or returns invalid schema output."""


@dataclass
class SummaryResult:
    """Validated structured summary returned by the configured summary agent."""

    title: str
    turn: str
    decisions: list[str] = field(default_factory=list)
    handoff: str = ""
    agent: str = ""
    model: str = ""
    effort: str = ""
    agy_conversation_id: str = ""


RunnerFn = Callable[[list[str], str, dict[str, str], int, str | None], subprocess.CompletedProcess[str]]


def _default_runner(
    cmd: list[str],
    cwd: str,
    env: dict[str, str],
    timeout_sec: int,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    if stdin_text is not None:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
        )
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        stdin=subprocess.DEVNULL,
    )


def _parse_json_object(raw_text: str, *, label: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise SummarizerError(f"{label} returned empty output")

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue

    raise SummarizerError(f"{label} output is not a valid JSON object")


def _extract_envelope_payload(stdout: str, *, agent: str) -> tuple[dict[str, Any], str]:
    """Parse agy/claude `--output-format json` envelope into (structured_output_dict, agy_conversation_id)."""
    parsed = _parse_json_object(stdout, label=f"{agent} -p")

    if agent == "claude" and parsed.get("is_error") is True:
        detail = str(parsed.get("result") or parsed.get("subtype") or "unknown error").strip()[:200]
        raise SummarizerError(f"claude -p returned error: {detail}")

    if agent == "agy" and str(parsed.get("status", "")).upper() in ("ERROR", "FAILED"):
        detail = str(parsed.get("error") or parsed.get("response") or parsed.get("status")).strip()[:200]
        raise SummarizerError(f"agy -p returned error: {detail}")

    conv_id = ""
    if agent == "agy":
        conv_id = str(parsed.get("conversation_id") or parsed.get("conversationId") or "").strip()

    so = parsed.get("structured_output")
    if isinstance(so, str):
        try:
            so = json.loads(so)
        except json.JSONDecodeError as exc:
            raise SummarizerError(f"structured_output string is invalid JSON: {exc}") from exc

    if not isinstance(so, dict):
        for fallback_key in ("result", "response"):
            val = parsed.get(fallback_key)
            if isinstance(val, str):
                try:
                    maybe = json.loads(val)
                    if isinstance(maybe, dict) and "turn" in maybe:
                        so = maybe
                        break
                except json.JSONDecodeError:
                    pass
            elif isinstance(val, dict) and "turn" in val:
                so = val
                break

    if not isinstance(so, dict):
        raise SummarizerError(f"{agent} -p response missing structured_output object")

    return so, conv_id


def _extract_codex_payload(out_path: Path, stdout: str) -> dict[str, Any]:
    """Read final structured JSON written by `codex exec -o <file>`, falling back to stdout."""
    raw = ""
    if out_path.is_file():
        raw = out_path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        raw = (stdout or "").strip()
    parsed = _parse_json_object(raw, label="codex exec")
    if isinstance(parsed.get("structured_output"), dict):
        return parsed["structured_output"]
    return parsed


def _agy_print_timeout(timeout_sec: int) -> str:
    inner = max(10, timeout_sec - 10) if timeout_sec >= 20 else max(5, timeout_sec - 2)
    return f"{inner}s"


def summarize_turn(
    turn: TurnRecord,
    cfg: HubConfig,
    *,
    current_title: str = "",
    runner: RunnerFn | None = None,
    executable: str | None = None,
    agy_bin: str | None = None,
) -> SummaryResult:
    """Invoke the configured summary agent in an isolated empty temp dir with AGENT_HUB_SKIP=1."""
    summary_cfg = cfg.summary
    agent = str(summary_cfg.get("agent", DEFAULT_SUMMARY_AGENT) or DEFAULT_SUMMARY_AGENT).strip().lower()
    if agent not in SUPPORTED_SUMMARY_AGENTS:
        allowed = ", ".join(SUPPORTED_SUMMARY_AGENTS)
        raise SummarizerError(f"unsupported summary agent: {agent!r} (expected one of: {allowed})")

    model = str(summary_cfg.get("model", "") or "").strip()
    effort = str(summary_cfg.get("effort", "") or "").strip().lower()
    if effort and not _EFFORT_RE.match(effort):
        raise SummarizerError(f"invalid summary effort value: {effort!r}")

    timeout_sec = max(10, int(summary_cfg.get("timeout_sec", DEFAULT_SUMMARY_TIMEOUT_SEC)))

    exe = executable or (agy_bin if agent == "agy" else None) or find_executable(agent)
    if not exe:
        raise SummarizerError(f"{agent} executable not found on PATH")

    prompt = build_summary_prompt(turn, agent=agent, current_title=current_title)
    run_fn = runner or _default_runner

    with tempfile.TemporaryDirectory(prefix="agent-hub-sum-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        schema_json = json.dumps(SUMMARY_SCHEMA, ensure_ascii=False)
        schema_path = tmp_path / "summary-schema.json"
        schema_path.write_text(schema_json, encoding="utf-8")
        codex_out_path = tmp_path / "codex-summary.json"
        stdin_text: str | None = None

        if agent == "agy":
            settings_path = tmp_path / "deny-settings.json"
            settings_obj = {
                "permissions": {
                    "allow": [],
                    "ask": [],
                    "deny": list(SUMMARY_DENY_RULES),
                }
            }
            settings_path.write_text(json.dumps(settings_obj, ensure_ascii=False), encoding="utf-8")

            cmd: list[str] = [exe]
            if model:
                cmd.extend(["--model", model])
            if effort:
                cmd.extend(["--effort", effort])
            cmd.extend(
                [
                    "--sandbox",
                    "--disable-slash-commands",
                    "--output-format",
                    "json",
                    "--json-schema",
                    str(schema_path),
                    "--print-timeout",
                    _agy_print_timeout(timeout_sec),
                    "--settings",
                    str(settings_path),
                    f"-p={prompt}",
                ]
            )
            stdin_text = None

        elif agent == "claude":
            cmd = [
                exe,
                "-p",
                "--safe-mode",
                "--no-session-persistence",
                "--tools",
                "",
                "--permission-prompts",
                "none",
                "--output-format",
                "json",
                "--json-schema",
                schema_json,
            ]
            if model:
                cmd.extend(["--model", model])
            if effort:
                cmd.extend(["--effort", effort])
            stdin_text = prompt

        else:  # codex
            cmd = [
                exe,
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "--no-subagents",
                "--ignore-user-config",
                "--ignore-rules",
                "-C",
                tmp_dir,
                "--output-schema",
                str(schema_path),
                "-o",
                str(codex_out_path),
            ]
            if model:
                cmd.extend(["-m", model])
            if effort:
                cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
            cmd.append("-")
            stdin_text = prompt

        # Inject AGENT_HUB_SKIP=1 ONLY into the child process env
        child_env = dict(os.environ)
        child_env["AGENT_HUB_SKIP"] = "1"

        try:
            proc = run_fn(cmd, tmp_dir, child_env, timeout_sec, stdin_text)
        except subprocess.TimeoutExpired as exc:
            raise SummarizerError(f"{agent} summary timed out after {timeout_sec}s") from exc
        except OSError as exc:
            raise SummarizerError(f"failed to run {agent} summarizer: {exc}") from exc

        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "").strip()[-240:]
            raise SummarizerError(f"{agent} summarizer exited with {proc.returncode}: {err_tail}")

        conv_id = ""
        if agent == "codex":
            so = _extract_codex_payload(codex_out_path, proc.stdout)
        else:
            so, conv_id = _extract_envelope_payload(proc.stdout, agent=agent)

    title = str(so.get("title", "")).strip() or current_title or f"{turn.project} 작업"
    turn_text = str(so.get("turn", "")).strip()
    if not turn_text:
        raise SummarizerError("structured_output.turn is empty")

    raw_decisions = so.get("decisions")
    decisions: list[str] = []
    if isinstance(raw_decisions, list):
        decisions = [str(item).strip() for item in raw_decisions if str(item).strip()]

    handoff = str(so.get("handoff", "")).strip()
    return SummaryResult(
        title=title,
        turn=turn_text,
        decisions=decisions,
        handoff=handoff,
        agent=agent,
        model=model,
        effort=effort,
        agy_conversation_id=conv_id,
    )
