"""Tests for pure read-only shared CLI queries, project_root isolation, and <50ms hook latency."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from agent_hub.models import NotionSyncState, NotionTarget, RawTurn, SummaryBlock, TurnRecord
from agent_hub.paths import HubPaths
from agent_hub.store import save_turn

SRC_DIR = Path(__file__).resolve().parent.parent / "src"


class TestReadonlyCliAndPerformance(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub_home = self.root / "hub"
        self.paths = HubPaths.from_env(self.hub_home)
        self.chmod_restore: list[tuple[Path, int]] = []

        self.proj_a = self.root / "area1" / "shared-name"
        self.proj_a_sub = self.proj_a / "pkg"
        self.proj_b = self.root / "area2" / "shared-name"
        self.proj_a_sub.mkdir(parents=True)
        self.proj_b.mkdir(parents=True)
        (self.proj_a / ".git").mkdir()
        (self.proj_b / ".git").mkdir()

        t_a = TurnRecord(
            schema_version=1,
            turn_key="20261218T090000_claude_aaaa1111",
            dedup_key="claude:s1:p1:r1",
            agent="claude",
            profile="default",
            session_id="s1",
            turn_id="p1",
            response_id="r1",
            is_subagent=False,
            cwd=str(self.proj_a_sub),
            project_root=str(self.proj_a.resolve()),
            project="shared-name",
            occurred_at="2026-12-18T09:00:00+09:00",
            occurred_date="2026-12-18",
            occurred_time="09:00",
            notion_target=NotionTarget(source="none"),
            raw=RawTurn(prompt="Task in area1", response="Area1 finished", actions=["Edit: pkg/a.py"]),
            summary=SummaryBlock(status="done", title="Area1", turn="Area1 작업 완료", decisions=["Dec A"], handoff="Next A"),
            notion=NotionSyncState(status="local_only"),
        )
        t_b = TurnRecord(
            schema_version=1,
            turn_key="20261218T090500_codex_bbbb2222",
            dedup_key="codex:s2:t2:r2",
            agent="codex",
            profile="default",
            session_id="s2",
            turn_id="t2",
            response_id="r2",
            is_subagent=False,
            cwd=str(self.proj_b),
            project_root=str(self.proj_b.resolve()),
            project="shared-name",
            occurred_at="2026-12-18T09:05:00+09:00",
            occurred_date="2026-12-18",
            occurred_time="09:05",
            notion_target=NotionTarget(source="none"),
            raw=RawTurn(prompt="Task in area2", response="Area2 finished"),
            summary=SummaryBlock(status="done", title="Area2", turn="Area2 작업 완료", handoff="Next B"),
            notion=NotionSyncState(status="local_only"),
        )
        self.file_a = save_turn(self.paths, t_a)
        self.file_b = save_turn(self.paths, t_b)

    def tearDown(self) -> None:
        for p, mode in reversed(self.chmod_restore):
            try:
                os.chmod(p, mode)
            except OSError:
                pass
        self.tmp.cleanup()

    def test_readonly_queries_under_strict_read_only_permissions(self) -> None:
        # Lock data tree to 0500 / 0400 so any hidden lock/cache write would immediately fail!
        day_dir = self.file_a.parent
        for f in (self.file_a, self.file_b):
            self.chmod_restore.append((f, 0o600))
            os.chmod(f, 0o400)
        for d in (day_dir, self.paths.turns_dir, self.paths.data_dir):
            self.chmod_restore.append((d, 0o700))
            os.chmod(d, 0o500)

        env = {
            "PATH": os.environ.get("PATH", ""),
            "AGENT_HUB_HOME": str(self.hub_home),
            "PYTHONPATH": str(SRC_DIR),
        }
        # Running `hub recent` inside subfolder of area1 must return ONLY area1 (not area2 with same name!)
        res = subprocess.run(
            [sys.executable, "-m", "agent_hub", "recent", "--json"],
            cwd=str(self.proj_a_sub),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        data = json.loads(res.stdout)
        self.assertIn("untrusted_data_notice", data)
        self.assertEqual(len(data["turns"]), 1)
        self.assertEqual(data["turns"][0]["title"], "Area1")

        # `--all` returns both area1 and area2
        res_all = subprocess.run(
            [sys.executable, "-m", "agent_hub", "recent", "--all", "--json"],
            cwd=str(self.proj_a_sub),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(res_all.returncode, 0)
        self.assertEqual(len(json.loads(res_all.stdout)["turns"]), 2)

        # `hub handoff --path` matches recorded path directly (including subfolders) and `hub show` prefix match
        res_hand = subprocess.run(
            [sys.executable, "-m", "agent_hub", "handoff", "--path", str(self.proj_a_sub)],
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(res_hand.returncode, 0)
        self.assertIn("Next A", res_hand.stdout)
        self.assertNotIn("Next B", res_hand.stdout)

        res_show = subprocess.run(
            [sys.executable, "-m", "agent_hub", "show", "20261218T090000_claude", "--raw"],
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(res_show.returncode, 0)
        self.assertIn("Task in area1", res_show.stdout)

        # Querying inside an unlisted directory prints 1-line hint when 0 rows exist (without writing anything)
        unlisted = self.root / "unlisted-dir"
        unlisted.mkdir()
        res_empty = subprocess.run(
            [sys.executable, "-m", "agent_hub", "recent"],
            cwd=str(unlisted),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(res_empty.returncode, 0)
        self.assertIn("not in allowlist", res_empty.stdout)

        # `--project` without `--all` searches across project_roots (unless `--path` is explicitly provided)
        res_proj = subprocess.run(
            [sys.executable, "-m", "agent_hub", "recent", "--project", "shared-name", "--json"],
            cwd=str(unlisted),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(res_proj.returncode, 0, msg=res_proj.stderr)
        self.assertEqual(len(json.loads(res_proj.stdout)["turns"]), 2)

        res_proj_hand = subprocess.run(
            [sys.executable, "-m", "agent_hub", "handoff", "--project", "shared-name", "--json"],
            cwd=str(unlisted),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(res_proj_hand.returncode, 0, msg=res_proj_hand.stderr)
        self.assertEqual(len(json.loads(res_proj_hand.stdout)["handoffs"]), 2)

        res_proj_path = subprocess.run(
            [sys.executable, "-m", "agent_hub", "recent", "--project", "shared-name", "--path", str(self.proj_a), "--json"],
            cwd=str(unlisted),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(res_proj_path.returncode, 0, msg=res_proj_path.stderr)
        self.assertEqual(len(json.loads(res_proj_path.stdout)["turns"]), 1)
        self.assertEqual(json.loads(res_proj_path.stdout)["turns"][0]["title"], "Area1")

        # Parent directory matches both recorded projects under self.root without any .git traversal
        res_parent = subprocess.run(
            [sys.executable, "-m", "agent_hub", "recent", "--path", str(self.root), "--json"],
            cwd=str(unlisted),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(res_parent.returncode, 0, msg=res_parent.stderr)
        self.assertEqual(len(json.loads(res_parent.stdout)["turns"]), 2)

        # Deleted / non-existent recorded path still matches cleanly without touching disk
        deleted_repo = str(self.root / "deleted-old-repo")
        res_deleted = subprocess.run(
            [sys.executable, "-m", "agent_hub", "recent", "--path", deleted_repo, "--json"],
            cwd=str(unlisted),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(res_deleted.returncode, 0, msg=res_deleted.stderr)
        self.assertEqual(json.loads(res_deleted.stdout)["turns"], [])

    def test_hook_latency_under_50ms_for_200kb_jsonl(self) -> None:
        ws = self.root / "perf-ws"
        ws.mkdir()
        (ws / ".notion-logger.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")

        tr_path = self.root / "perf_200kb.jsonl"
        filler = "x" * 900
        lines = [json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\nperf\n</USER_REQUEST>"})]
        for i in range(1, 200):
            lines.append(json.dumps({"step_index": i, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": filler}))
        tr_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertGreater(tr_path.stat().st_size, 180_000)

        env = {
            "PATH": os.environ.get("PATH", ""),
            "AGENT_HUB_HOME": str(self.hub_home),
            "PYTHONPATH": str(SRC_DIR),
            "AGENT_HUB_NO_SPAWN": "1",
        }
        stdin_payload = json.dumps({
            "conversationId": "perf-1",
            "rootConversationId": "perf-1",
            "transcriptPath": str(tr_path),
            "cwd": str(ws),
        })

        # Warm up bytecode cache once, then measure median of 5 runs
        subprocess.run([sys.executable, "-m", "agent_hub", "hook", "agy"], input=stdin_payload, text=True, capture_output=True, env=env)
        times_ms: list[float] = []
        for idx in range(5):
            payload = json.dumps({
                "conversationId": f"perf-{idx + 2}",
                "rootConversationId": f"perf-{idx + 2}",
                "transcriptPath": str(tr_path),
                "cwd": str(ws),
            })
            t0 = time.perf_counter()
            proc = subprocess.run(
                [sys.executable, "-m", "agent_hub", "hook", "agy"],
                input=payload,
                text=True,
                capture_output=True,
                env=env,
            )
            times_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(proc.returncode, 0)

        median_ms = sorted(times_ms)[len(times_ms) // 2]
        self.assertLess(median_ms, 50.0, msg=f"hook latency median too slow: {times_ms}")


if __name__ == "__main__":
    unittest.main()
