"""Tests for setup / status / remove idempotency, safety backups, broken JSON abort, and allowlist visibility."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_hub.hooks_mgr import add_allowlist, add_profile, collect_status, remove_hub, scan_profile_candidates, setup_hub
from agent_hub.paths import HubPaths

SRC_DIR = Path(__file__).resolve().parent.parent / "src"


class TestHooksManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir()
        self.hub_home = self.fake_home / ".agent-hub"
        # Pre-existing empty data directory (as seen in user verification step) must be tolerated!
        (self.hub_home / "data").mkdir(parents=True)
        self.paths = HubPaths.from_env(self.hub_home)

        # Pre-populate realistic Claude, Codex, and agy config files with non-hub settings & Rex hooks
        (self.fake_home / ".claude").mkdir()
        (self.fake_home / ".claude" / "settings.json").write_text(
            json.dumps({
                "model": "claude-sonnet",
                "hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": "rex hook session"}]}],
                    "Stop": [{"hooks": [{"type": "command", "command": "legacy_custom_stop.py"}]}],
                },
            }),
            encoding="utf-8",
        )
        (self.fake_home / ".codex").mkdir()
        (self.fake_home / ".codex" / "hooks.json").write_text(
            json.dumps({
                "hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": "rex codex start"}]}],
                }
            }),
            encoding="utf-8",
        )
        (self.fake_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        (self.fake_home / ".gemini" / "antigravity-cli" / "settings.json").write_text(
            json.dumps({"permissions": {"allow": ["read_file(/tmp/other)"]}}),
            encoding="utf-8",
        )
        # Extra discovered profile candidate
        (self.fake_home / ".claude-work").mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_idempotent_setup_backups_warnings_and_clean_remove(self) -> None:
        res1 = setup_hub(
            self.paths,
            non_interactive=True,
            database_id="aaaabbbbccccddddeeeeffff00001111",
            home_dir=self.fake_home,
        )
        # Empty allowlist is valid -> reported in infos, NOT warnings
        self.assertFalse(any("default_db_allowlist is empty" in w for w in res1["warnings"]))
        self.assertTrue(any("default_db_allowlist is empty" in i for i in res1["infos"]))
        # Coexisting Stop hook in .claude triggers WARNING
        self.assertTrue(any("other Stop hook" in w for w in res1["warnings"]))
        # Safety backups were created under <HUB_HOME>/data/backups/
        backups = list(self.paths.backups_dir.iterdir())
        self.assertGreaterEqual(len(backups), 2)
        # Shared SKILL.md installed
        self.assertTrue((self.fake_home / ".agents" / "skills" / "agent-hub" / "SKILL.md").is_file())
        # agy permissions.allow contains dynamic hub home read_file rule + preserves existing rule
        agy_settings = json.loads((self.fake_home / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
        self.assertIn("read_file(/tmp/other)", agy_settings["permissions"]["allow"])
        self.assertTrue(any("read_file(" in r for r in agy_settings["permissions"]["allow"]))

        # 2nd setup run must be idempotent for Stop hooks & permissions
        claude_before = (self.fake_home / ".claude" / "settings.json").read_text(encoding="utf-8")
        res2 = setup_hub(self.paths, non_interactive=True, home_dir=self.fake_home)
        claude_after = (self.fake_home / ".claude" / "settings.json").read_text(encoding="utf-8")
        self.assertEqual(claude_before, claude_after)
        self.assertFalse(any("registered Stop hook" in a for a in res2["actions"]))

        # Profile scan finds .claude-work without auto-registering
        cands = scan_profile_candidates(self.fake_home)
        self.assertTrue(any(c["name"] == "work" for c in cands))
        add_profile(self.paths, "claude", str(self.fake_home / ".claude-work"), name="work")
        add_allowlist(self.paths, str(self.fake_home / "ws"), mode="prefix")

        st = collect_status(self.paths, home_dir=self.fake_home)
        self.assertEqual(st["profiles"][1]["trust_state"], "unknown")  # codex
        self.assertTrue(st["profiles"][2]["read_allow_rule"])  # agy

        # Remove cleans ONLY agent-hub items while keeping Rex SessionStart, legacy stop, model, and other agy rules
        remove_hub(self.paths, home_dir=self.fake_home)
        claude_final = json.loads((self.fake_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(claude_final["model"], "claude-sonnet")
        self.assertEqual(len(claude_final["hooks"]["SessionStart"]), 1)
        self.assertEqual(len(claude_final["hooks"]["Stop"]), 1)
        self.assertEqual(claude_final["hooks"]["Stop"][0]["hooks"][0]["command"], "legacy_custom_stop.py")

        agy_final = json.loads((self.fake_home / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(agy_final["permissions"]["allow"], ["read_file(/tmp/other)"])
        self.assertFalse((self.fake_home / ".agents" / "skills" / "agent-hub" / "SKILL.md").exists())

    def test_broken_json_aborts_without_modifying_target(self) -> None:
        broken_text = "{invalid json here"
        (self.fake_home / ".codex" / "hooks.json").write_text(broken_text, encoding="utf-8")
        with self.assertRaises(ValueError):
            setup_hub(self.paths, non_interactive=True, agent_filter="codex", home_dir=self.fake_home)
        self.assertEqual((self.fake_home / ".codex" / "hooks.json").read_text(encoding="utf-8"), broken_text)

    def test_non_allowlisted_hook_does_not_write_state_files(self) -> None:
        setup_hub(self.paths, non_interactive=True, home_dir=self.fake_home)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "AGENT_HUB_HOME": str(self.hub_home),
            "PYTHONPATH": str(SRC_DIR),
            "AGENT_HUB_NO_SPAWN": "1",
        }
        unlisted = self.root / "unlisted-repo"
        unlisted.mkdir()
        proc = subprocess.run(
            [sys.executable, "-m", "agent_hub", "hook", "agy"],
            input=json.dumps({
                "conversationId": "c1",
                "rootConversationId": "c1",
                "cwd": str(unlisted),
                "lastUserInput": "test",
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout.strip()), {"decision": "allow"})
        self.assertFalse(self.paths.profile_status_file.exists())
        st = collect_status(self.paths, home_dir=self.fake_home)
        self.assertNotIn("allowlist_skips", st)
        self.assertFalse(any("default_db_allowlist is empty" in w for w in st["warnings"]))


if __name__ == "__main__":
    unittest.main()
