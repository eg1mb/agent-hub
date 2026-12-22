"""Tests for claude / codex / agy adapters, masker, truncation, and tool filters."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_hub.adapters import extract_turn
from agent_hub.adapters.base import (
    has_mutating_verb,
    is_bash_readonly,
    is_recordable_action,
    split_tool_name_words,
)
from agent_hub.masker import REDACTED, mask_secrets, truncate_head_tail

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SRC_DIR = Path(__file__).resolve().parent.parent / "src"


class TestAdaptersAndMasking(unittest.TestCase):
    def test_masker_and_truncation(self) -> None:
        secret_sample = (
            "token=ntn_1234567890abcdef and key=sk-proj-abcdef123456789012345 "
            "and Authorization: Bearer abcdef1234567890ghij"
        )
        masked = mask_secrets(secret_sample)
        self.assertNotIn("ntn_1234567890", masked)
        self.assertNotIn("sk-proj-abcdef", masked)
        self.assertNotIn("abcdef1234567890ghij", masked)
        self.assertIn(REDACTED, masked)

        long_text = ("A" * 2100) + ("M" * 500) + ("Z" * 2100)
        cut = truncate_head_tail(long_text, head=2000, tail=2000)
        self.assertTrue(cut.startswith("A" * 2000))
        self.assertTrue(cut.endswith("Z" * 2000))
        self.assertIn("chars omitted", cut)

    def test_tool_filters(self) -> None:
        # Read-only shell commands (with fd duplication, escaped pipe in quotes, wrappers, verification, nav)
        self.assertTrue(is_bash_readonly("git status && ls -la"))
        self.assertTrue(is_bash_readonly("head -n 5 foo.py 2>/dev/null"))
        self.assertTrue(is_bash_readonly("rg 'a\\|b' src 2>&1 | head -n 5"))
        self.assertTrue(is_bash_readonly("uv run pytest -q"))
        self.assertTrue(is_bash_readonly("FOO=1 poetry run python3 -m py_compile a.py"))
        self.assertTrue(is_bash_readonly("make test"))
        self.assertTrue(is_bash_readonly("git -C /tmp/repo status"))
        self.assertTrue(is_bash_readonly("cd /x && ls"))
        self.assertTrue(is_bash_readonly("pushd /x && pwd && popd"))
        self.assertTrue(is_bash_readonly("python3 -m unittest"))
        self.assertTrue(is_bash_readonly("python3 -m unittest discover -s tests"))
        self.assertTrue(is_bash_readonly("rg tee src"))
        self.assertTrue(is_bash_readonly("ls\npwd"))
        self.assertTrue(is_bash_readonly("echo 'line1\nrm -rf /tmp/x'"))
        self.assertTrue(is_bash_readonly("echo '$(touch x)'"))

        # Mutating shell commands (including multiline, command substitution, tee command position)
        self.assertFalse(is_bash_readonly("echo hi > out.txt"))
        self.assertFalse(is_bash_readonly("echo hi | tee out.txt"))
        self.assertFalse(is_bash_readonly("echo hi | sudo tee out.txt"))
        self.assertFalse(is_bash_readonly("echo ok\nrm -rf /tmp/x"))
        self.assertFalse(is_bash_readonly("ls\nmkdir foo"))
        self.assertFalse(is_bash_readonly("ls $(touch x)"))
        self.assertFalse(is_bash_readonly('ls "$(touch x)"'))
        self.assertFalse(is_bash_readonly("ls `touch y`"))
        self.assertFalse(is_bash_readonly("cd /x && rm -f a"))
        self.assertFalse(is_bash_readonly("sed -i '' 's/a/b/' f.txt"))
        self.assertFalse(is_bash_readonly("find . -name '*.tmp' -delete"))
        self.assertFalse(is_bash_readonly("curl -o out.json https://example.com"))
        self.assertFalse(is_bash_readonly("python3 scripts/run.py"))

        # Explicit tools & conversation/task orchestration exclusions + unknown-tool default-exclude
        self.assertFalse(is_recordable_action("read_file", {"Path": "a.py"}))
        self.assertFalse(is_recordable_action("finish", {}))
        self.assertTrue(is_recordable_action("edit_file", {"Path": "a.py"}))

        for non_mutating in (
            "list_assets",
            "get_settings",
            "read_input",
            "get_address",
            "list_posts",
            "dispatch_status",
            "exec",
            "wait",
            "HTTPRequest",
            "createissue",
            "send_message_to_user_async",
            "SendMessage",
            "PushNotification",
            "TaskCreate",
            "TaskUpdate",
        ):
            self.assertFalse(is_recordable_action(non_mutating, {}), msg=non_mutating)

        self.assertEqual(split_tool_name_words("HTTPRequest"), ["http", "request"])
        self.assertEqual(split_tool_name_words("createIssue"), ["create", "issue"])
        self.assertEqual(split_tool_name_words("notion-create-pages"), ["notion", "create", "pages"])
        self.assertEqual(split_tool_name_words("createissue"), ["createissue"])
        self.assertEqual(split_tool_name_words("v2SendMail"), ["v", "2", "send", "mail"])

        for mutating in ("createIssue", "notion-create-pages", "v2SendMail", "slack_post_message", "git_commit"):
            self.assertTrue(has_mutating_verb(mutating), msg=mutating)
            self.assertTrue(is_recordable_action(mutating, {}), msg=mutating)

    def test_claude_adapter_incremental_and_skip(self) -> None:
        stdin_1 = {
            "session_id": "cc-sess-001",
            "prompt_id": "p-100",
            "last_assistant_message": "Initial response while background test runs.",
            "transcript_path": str(FIXTURES / "claude_transcript.jsonl"),
            "cwd": "/tmp/ws",
            "background_tasks": [{"id": "bg-1"}],
        }
        ext1 = extract_turn("claude", stdin_1, last_action_cursor=0)
        self.assertFalse(ext1.skip)
        self.assertEqual(ext1.turn_id, "p-100")
        self.assertEqual(ext1.prompt, "Implement path allowlist")
        self.assertEqual(ext1.agent_meta["background_tasks_count"], 1)
        # tu-1 Read, tu-3 git status, and tu-4 python3 -m unittest filtered out -> Edit remains
        self.assertEqual(ext1.actions, ["Edit: /tmp/ws/config.py"])
        self.assertEqual(ext1.new_action_cursor, 1)

        # 2nd Stop on same prompt_id with different last_assistant_message & 1 new action
        with tempfile.TemporaryDirectory() as tmp:
            tcopy = Path(tmp) / "cc.jsonl"
            base_text = (FIXTURES / "claude_transcript.jsonl").read_text(encoding="utf-8")
            extra_line = json.dumps({
                "type": "assistant",
                "uuid": "a-104",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Background finished, updated store."},
                        {"type": "tool_use", "id": "tu-5", "name": "Write", "input": {"file_path": "/tmp/ws/new.py"}},
                    ],
                },
                "entrypoint": "cli",
            })
            tcopy.write_text(base_text + extra_line + "\n", encoding="utf-8")
            stdin_2 = {
                "session_id": "cc-sess-001",
                "prompt_id": "p-100",
                "last_assistant_message": "Background finished, updated store.",
                "transcript_path": str(tcopy),
                "cwd": "/tmp/ws",
                "background_tasks": [],
            }
            ext2 = extract_turn("claude", stdin_2, last_action_cursor=ext1.new_action_cursor)
            self.assertNotEqual(ext1.response_id, ext2.response_id)
            self.assertEqual(ext2.actions, ["Write: /tmp/ws/new.py"])

        # Subagent skip
        sub_ext = extract_turn("claude", {**stdin_1, "agent_id": "sub-123"})
        self.assertTrue(sub_ext.skip)
        self.assertEqual(sub_ext.skip_reason, "subagent")

        # Non-interactive sdk-cli skip
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "sdk.jsonl"
            tp.write_text(
                json.dumps({"type": "user", "uuid": "u1", "message": {"role": "user", "content": "hi"}, "entrypoint": "sdk-cli"}) + "\n"
                + json.dumps({"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}, "entrypoint": "sdk-cli"}) + "\n",
                encoding="utf-8",
            )
            sdk_ext = extract_turn("claude", {**stdin_1, "transcript_path": str(tp)})
            self.assertTrue(sdk_ext.skip)
            self.assertEqual(sdk_ext.skip_reason, "non_interactive_sdk_cli")

    def test_codex_adapter_subagent_and_exec_skip(self) -> None:
        stdin = {
            "session_id": "codex-sess-0178",
            "turn_id": "turn-01",
            "last_assistant_message": "Refactored single-request Notion toggles.",
            "transcript_path": str(FIXTURES / "codex_rollout.jsonl"),
            "cwd": "/tmp/ws",
        }
        ext = extract_turn("codex", stdin)
        self.assertFalse(ext.skip)
        # Must ignore <environment_context>, <external_codex_apps_...>, and <codex_internal_context> and pick turn-01 UserMessage
        self.assertEqual(ext.prompt, "Refactor Notion toggle builder")
        self.assertEqual(ext.agent_meta, {})
        self.assertEqual(ext.response, "Refactored single-request Notion toggles.")
        # Must NOT include JS custom_tool_call exec, rg 2>&1 readonly cmd, get_settings, web.search, or turn-old
        self.assertEqual(
            ext.actions,
            [
                "command: python3 /tmp/ws/gen.py",
                "apply_patch: update /tmp/ws/notion_client.py",
                "notion-create-pages: Release Note",
            ],
        )

        # Also test selecting rollout without stdin last_assistant_message uses final_answer/task_complete
        ext_no_stdin_msg = extract_turn("codex", {**stdin, "last_assistant_message": ""})
        self.assertEqual(ext_no_stdin_msg.response, "Refactored single-request Notion toggles.")

        # exec skip
        with tempfile.TemporaryDirectory() as tmp:
            exec_file = Path(tmp) / "exec.jsonl"
            exec_file.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "e1", "source": "exec", "originator": "codex_exec"}}) + "\n",
                encoding="utf-8",
            )
            res = extract_turn("codex", {**stdin, "transcript_path": str(exec_file)})
            self.assertTrue(res.skip)
            self.assertEqual(res.skip_reason, "non_interactive_exec")

            # subagent skip
            sub_file = Path(tmp) / "sub.jsonl"
            sub_file.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "s1", "source": {"subagent": {"thread_spawn": {"depth": 1}}}}}) + "\n",
                encoding="utf-8",
            )
            res_sub = extract_turn("codex", {**stdin, "transcript_path": str(sub_file)})
            self.assertTrue(res_sub.skip)
            self.assertEqual(res_sub.skip_reason, "subagent")

    def test_agy_adapter_2nd_stop_fully_idle_and_stdout_allow(self) -> None:
        # transcriptPath points to transcript.jsonl -> resolves sibling transcript_full.jsonl
        fake_transcript_pointer = str(FIXTURES / "agy_transcript.jsonl")
        # Wait: our fixture directory has agy_transcript_full.jsonl directly
        stdin_1 = {
            "conversationId": "conv-1",
            "rootConversationId": "conv-1",
            "transcriptPath": fake_transcript_pointer,
            "cwd": "/tmp/ws",
            "lastUserInput": "Implement allowlist option 2",
            "fullyIdle": False,
            "terminationReason": "NO_TOOL_CALL",
        }
        # Also test direct pointer to agy_transcript_full.jsonl and sibling fallback
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            full_p = td / "transcript_full.jsonl"
            steps = (FIXTURES / "agy_transcript_full.jsonl").read_text(encoding="utf-8").splitlines()
            # 1st Stop sees steps 0..1 only
            full_p.write_text("\n".join(steps[:2]) + "\n", encoding="utf-8")
            ext1 = extract_turn("agy", {**stdin_1, "transcriptPath": str(td / "transcript.jsonl")})
            self.assertFalse(ext1.skip)
            self.assertFalse(ext1.agent_meta["fully_idle"])  # stored as metadata, NOT skipped
            self.assertEqual(ext1.prompt, "Implement allowlist option 2")
            self.assertEqual(ext1.turn_id, "0")
            self.assertEqual(ext1.response_id, "1")
            self.assertEqual(ext1.actions, ["edit_file: /tmp/ws/config.py"])
            self.assertEqual(ext1.new_action_cursor, 1)

            # 2nd Stop sees steps 0..3 (auto nudge step 2 ignored, step 1 actions excluded via cursor!)
            full_p.write_text("\n".join(steps) + "\n", encoding="utf-8")
            ext2 = extract_turn(
                "agy",
                {**stdin_1, "transcriptPath": str(td / "transcript.jsonl"), "fullyIdle": True},
                last_action_cursor=ext1.new_action_cursor,
            )
            self.assertFalse(ext2.skip)
            self.assertTrue(ext2.agent_meta["fully_idle"])
            self.assertEqual(ext2.turn_id, "0")
            self.assertEqual(ext2.response_id, "3")
            self.assertEqual(ext2.actions, ["write_file: /tmp/ws/store.py"])

            # Verify workspacePaths[0] fallback when stdin.cwd is omitted/empty
            ext_ws = extract_turn(
                "agy",
                {
                    "conversationId": "conv-ws",
                    "rootConversationId": "conv-ws",
                    "workspacePaths": ["/tmp/from-workspace-paths"],
                    "transcriptPath": str(td / "transcript.jsonl"),
                    "lastUserInput": "hi",
                },
            )
            self.assertEqual(ext_ws.cwd, "/tmp/from-workspace-paths")

        # Verify CLI `hub hook agy` ALWAYS outputs {"decision":"allow"} even when skipped via allowlist or AGENT_HUB_SKIP=1
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "PATH": os.environ.get("PATH", ""),
                "AGENT_HUB_HOME": str(Path(tmp) / "hub"),
                "PYTHONPATH": str(SRC_DIR),
                "AGENT_HUB_NO_SPAWN": "1",
            }
            # Case A: skipped by allowlist (Option 2)
            proc = subprocess.run(
                [sys.executable, "-m", "agent_hub", "hook", "agy"],
                input=json.dumps({
                    "conversationId": "c1",
                    "rootConversationId": "c1",
                    "cwd": str(Path(tmp) / "unlisted"),
                    "lastUserInput": "hi",
                }),
                text=True,
                capture_output=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout.strip()), {"decision": "allow"})

            # Case B: AGENT_HUB_SKIP=1
            proc_skip = subprocess.run(
                [sys.executable, "-m", "agent_hub", "hook", "agy"],
                input="{}",
                text=True,
                capture_output=True,
                env={**env, "AGENT_HUB_SKIP": "1"},
            )
            self.assertEqual(proc_skip.returncode, 0)
            self.assertEqual(json.loads(proc_skip.stdout.strip()), {"decision": "allow"})


if __name__ == "__main__":
    unittest.main()
