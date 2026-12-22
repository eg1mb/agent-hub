"""Tests for occurred_date attribution, concurrent hooks, and session_map locking."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_hub import store
from agent_hub.models import AllowlistEntry, HubConfig, NotionSyncState, NotionTarget, RawTurn, SummaryBlock, TurnRecord
from agent_hub.notion_client import NotionClient
from agent_hub.paths import HubPaths
from agent_hub.store import iter_turn_files, load_session_map, read_turn, save_turn, save_turn_if_new, update_session_entry
from agent_hub.worker import run_worker

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
KST = timezone(timedelta(hours=9))


class TestStoreAndConcurrency(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub_home = self.root / "hub"
        self.paths = HubPaths.from_env(self.hub_home)
        self.work_dir = self.root / "work"
        self.work_dir.mkdir()
        (self.work_dir / ".notion-logger.json").write_text(
            json.dumps({"enabled": False}),  # local_only without remote Notion call
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_midnight_occurred_date_preserved_when_synced_next_day(self) -> None:
        turn = TurnRecord(
            schema_version=1,
            turn_key="20261217T235910_codex_a1b2c3d4",
            dedup_key="codex:s1:t1:r1",
            agent="codex",
            profile="default",
            session_id="s1",
            turn_id="t1",
            response_id="r1",
            is_subagent=False,
            cwd=str(self.work_dir),
            project_root=str(self.work_dir),
            project="work",
            rex_block="",
            occurred_at="2026-12-17T23:59:10+09:00",
            occurred_date="2026-12-17",
            occurred_time="23:59",
            notion_target=NotionTarget(source="none"),
            raw=RawTurn(prompt="late task", response="done before midnight"),
            summary=SummaryBlock(status="skipped"),
            notion=NotionSyncState(status="pending"),
        )
        fpath = save_turn(self.paths, turn)
        self.assertIn("2026-12-17", str(fpath))

        # Run worker at 00:01 on 2026-12-18 -> occurred_date/time must stay 2026-12-17 23:59
        stats = run_worker(
            self.paths,
            cfg=HubConfig.default(),
            notion_client=NotionClient(),
            now_fn=lambda: datetime(2026, 12, 18, 0, 1, 5, tzinfo=KST),
        )
        self.assertEqual(stats["local_only"], 1)
        loaded = read_turn(fpath)
        assert loaded is not None
        self.assertEqual(loaded.occurred_date, "2026-12-17")
        self.assertEqual(loaded.occurred_time, "23:59")

    def test_parallel_hooks_permissions_and_post_unlock_rescan(self) -> None:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "AGENT_HUB_HOME": str(self.hub_home),
            "PYTHONPATH": str(SRC_DIR),
            "AGENT_HUB_NO_SPAWN": "1",
        }
        # Create transcripts for 3 agents running concurrently
        cc_tr = self.root / "cc.jsonl"
        cc_tr.write_text(
            json.dumps({"type": "user", "uuid": "u1", "message": {"role": "user", "content": "cc prompt"}}) + "\n"
            + json.dumps({"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "cc reply"}]}}) + "\n",
            encoding="utf-8",
        )
        cx_tr = self.root / "cx.jsonl"
        cx_tr.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "cx1", "source": "cli"}}) + "\n"
            + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "codex prompt"}}) + "\n",
            encoding="utf-8",
        )
        ag_tr = self.root / "transcript_full.jsonl"
        ag_tr.write_text(
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\nagy prompt\n</USER_REQUEST>"}) + "\n"
            + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "agy reply"}) + "\n",
            encoding="utf-8",
        )

        jobs = [
            ("claude", {"session_id": "s-cc", "prompt_id": "p1", "last_assistant_message": "cc reply", "transcript_path": str(cc_tr), "cwd": str(self.work_dir)}),
            ("codex", {"session_id": "s-cx", "turn_id": "t1", "last_assistant_message": "cx reply", "transcript_path": str(cx_tr), "cwd": str(self.work_dir)}),
            ("agy", {"conversationId": "s-ag", "rootConversationId": "s-ag", "transcriptPath": str(self.root / "transcript.jsonl"), "cwd": str(self.work_dir)}),
        ]

        def invoke(item: tuple[str, dict]) -> subprocess.CompletedProcess[str]:
            ag, payload = item
            return subprocess.run(
                [sys.executable, "-m", "agent_hub", "hook", ag],
                input=json.dumps(payload),
                text=True,
                capture_output=True,
                env=env,
            )

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(invoke, jobs))
        for res in results:
            self.assertEqual(res.returncode, 0)

        files = iter_turn_files(self.paths)
        self.assertEqual(len(files), 3)
        for f in files:
            mode = stat.S_IMODE(f.stat().st_mode)
            self.assertEqual(mode, 0o600)
        self.assertEqual(stat.S_IMODE(self.paths.turns_dir.stat().st_mode), 0o700)

        # Verify worker drains all 3 cleanly even when summary disabled
        cfg = HubConfig.default()
        cfg.summary["enabled"] = False
        stats = run_worker(self.paths, cfg=cfg, notion_client=NotionClient())
        self.assertEqual(stats["processed"], 3)
        self.assertEqual(stats["local_only"], 3)

    def test_session_map_concurrent_updates_no_loss(self) -> None:
        self.paths.state_dir.mkdir(parents=True, exist_ok=True)

        def write_key(idx: int) -> None:
            update_session_entry(
                self.paths,
                f"db1:codex:sess-{idx}",
                {"parent_id": f"p-{idx}", "title": f"title-{idx}", "days": {}},
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(write_key, range(12)))

        mappings = load_session_map(self.paths)
        self.assertEqual(len(mappings), 12)

    def test_save_failure_does_not_mark_dedup_key(self) -> None:
        turn = TurnRecord(
            schema_version=1,
            turn_key="20261218T123000_claude_retry1",
            dedup_key="claude:s-fail:p1:r1",
            agent="claude",
            profile="default",
            session_id="s-fail",
            turn_id="p1",
            response_id="r1",
            is_subagent=False,
            cwd=str(self.work_dir),
            project_root=str(self.work_dir),
            project="work",
            rex_block="",
            occurred_at="2026-12-18T12:30:00+09:00",
            occurred_date="2026-12-18",
            occurred_time="12:30",
            notion_target=NotionTarget(source="none"),
            raw=RawTurn(prompt="retry", response="ok"),
            summary=SummaryBlock(status="skipped"),
            notion=NotionSyncState(status="pending"),
        )
        orig_save = store.save_turn
        try:
            def boom(*args, **kwargs):
                raise OSError("simulated disk write failure")

            store.save_turn = boom
            with self.assertRaises(OSError):
                save_turn_if_new(
                    self.paths,
                    turn=turn,
                    dedup_key=turn.dedup_key,
                    scope_key="claude:s-fail:p1",
                    new_cursor=1,
                    timestamp="2026-12-18T12:30:00+09:00",
                )
        finally:
            store.save_turn = orig_save

        # Retry after transient failure MUST succeed instead of being permanently dedup-skipped!
        saved = save_turn_if_new(
            self.paths,
            turn=turn,
            dedup_key=turn.dedup_key,
            scope_key="claude:s-fail:p1",
            new_cursor=1,
            timestamp="2026-12-18T12:30:01+09:00",
        )
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertTrue(saved.is_file())
        # Second attempt with identical dedup_key MUST now be skipped
        dup = save_turn_if_new(
            self.paths,
            turn=turn,
            dedup_key=turn.dedup_key,
            scope_key="claude:s-fail:p1",
            new_cursor=1,
            timestamp="2026-12-18T12:30:02+09:00",
        )
        self.assertIsNone(dup)


if __name__ == "__main__":
    unittest.main()
