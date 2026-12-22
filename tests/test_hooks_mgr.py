"""Tests for setup / status / remove idempotency, safety backups, broken JSON abort, and allowlist visibility."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_hub.hooks_mgr import (
    _expose_cli_windows,
    _merge_windows_user_path,
    _prune_windows_user_path,
    _remove_cli_windows,
    add_allowlist,
    add_profile,
    collect_status,
    remove_hub,
    scan_profile_candidates,
    setup_hub,
)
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
        # Windows cmd wrappers generated for both agent-hub and hub
        self.assertTrue((self.paths.bin_dir / "agent-hub.cmd").is_file())
        self.assertTrue((self.paths.bin_dir / "hub.cmd").is_file())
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

    def test_posix_path_symlink_create_idempotent_collision_and_remove(self) -> None:
        local_bin = self.fake_home / ".local" / "bin"
        path_with_local_bin = f"{local_bin}{os.pathsep}/usr/bin"

        # 1) When ~/.local/bin is NOT on PATH -> no symlinks, CLI PATH tip in infos
        res_tip = setup_hub(
            self.paths,
            non_interactive=True,
            home_dir=self.fake_home,
            path_env="/usr/bin",
        )
        self.assertFalse((local_bin / "hub").exists())
        self.assertFalse((local_bin / "agent-hub").exists())
        self.assertTrue(any("CLI PATH tip" in i for i in res_tip["infos"]))

        # 2) no_path=True -> skips symlink creation and PATH tip
        res_skip = setup_hub(
            self.paths,
            non_interactive=True,
            home_dir=self.fake_home,
            path_env=path_with_local_bin,
            no_path=True,
        )
        self.assertFalse((local_bin / "hub").exists())
        self.assertFalse(any("CLI PATH tip" in i for i in res_skip["infos"]))

        # 3) When ~/.local/bin IS on PATH -> creates symlinks for both commands
        res_link = setup_hub(
            self.paths,
            non_interactive=True,
            home_dir=self.fake_home,
            path_env=path_with_local_bin,
        )
        self.assertTrue((local_bin / "hub").is_symlink())
        self.assertTrue((local_bin / "agent-hub").is_symlink())
        self.assertEqual((local_bin / "hub").resolve(), (self.paths.bin_dir / "hub").resolve())
        self.assertEqual((local_bin / "agent-hub").resolve(), (self.paths.bin_dir / "agent-hub").resolve())
        self.assertTrue(any("linked " in a and "/hub ->" in a for a in res_link["actions"]))
        self.assertTrue(any("linked " in a and "/agent-hub ->" in a for a in res_link["actions"]))

        # 4) 2nd setup run is idempotent
        res_again = setup_hub(
            self.paths,
            non_interactive=True,
            home_dir=self.fake_home,
            path_env=path_with_local_bin,
        )
        self.assertFalse(any("linked " in a or "updated symlink" in a for a in res_again["actions"]))

        # 5) remove_hub cleans only our symlinks
        rem = remove_hub(self.paths, home_dir=self.fake_home)
        self.assertFalse((local_bin / "hub").is_symlink())
        self.assertFalse((local_bin / "agent-hub").is_symlink())
        self.assertTrue(any("removed symlink" in m for m in rem["removed"]))

        # 6) Pre-existing foreign file at ~/.local/bin/hub -> warn & skip, still link agent-hub
        local_bin.mkdir(parents=True, exist_ok=True)
        foreign_hub = local_bin / "hub"
        foreign_hub.write_text("#!/bin/sh\necho foreign\n", encoding="utf-8")
        res_col = setup_hub(
            self.paths,
            non_interactive=True,
            home_dir=self.fake_home,
            path_env=path_with_local_bin,
        )
        self.assertTrue(any("skipped symlink" in w and "hub" in w for w in res_col["warnings"]))
        self.assertFalse(foreign_hub.is_symlink())
        self.assertEqual(foreign_hub.read_text(encoding="utf-8"), "#!/bin/sh\necho foreign\n")
        self.assertTrue((local_bin / "agent-hub").is_symlink())

        # remove_hub leaves foreign hub untouched while removing agent-hub
        remove_hub(self.paths, home_dir=self.fake_home)
        self.assertTrue(foreign_hub.is_file())
        self.assertFalse(foreign_hub.is_symlink())
        self.assertFalse((local_bin / "agent-hub").is_symlink())

    def test_windows_user_path_helpers_and_env_ops(self) -> None:
        # Pure string helpers: case-insensitive dedup, trailing backslash normalization, clean prune
        merged, changed = _merge_windows_user_path("C:\\Tools;C:\\Users\\dev\\bin\\\\", "C:\\Users\\dev\\.agent-hub\\bin")
        self.assertTrue(changed)
        self.assertEqual(merged, "C:\\Tools;C:\\Users\\dev\\bin\\\\;C:\\Users\\dev\\.agent-hub\\bin")

        merged2, changed2 = _merge_windows_user_path(merged, "c:\\users\\dev\\.agent-hub\\bin\\")
        self.assertFalse(changed2)
        self.assertEqual(merged2, merged)

        pruned, p_changed = _prune_windows_user_path(merged, "C:\\USERS\\DEV\\.AGENT-HUB\\BIN\\\\")
        self.assertTrue(p_changed)
        self.assertEqual(pruned, "C:\\Tools;C:\\Users\\dev\\bin\\\\")

        pruned2, p_changed2 = _prune_windows_user_path(pruned, "C:\\Users\\dev\\.agent-hub\\bin")
        self.assertFalse(p_changed2)
        self.assertEqual(pruned2, pruned)

        # Mock win_env_ops lifecycle
        state = {"val": r"C:\Tools", "type": 2, "writes": 0, "broadcasts": 0}

        def read_fn() -> tuple[str, int]:
            return state["val"], state["type"]

        def write_fn(val: str, reg_type: int) -> None:
            state["val"] = val
            state["type"] = reg_type
            state["writes"] += 1

        def broadcast_fn() -> None:
            state["broadcasts"] += 1

        ops = (read_fn, write_fn, broadcast_fn)

        # dry_run makes no write/broadcast
        acts_dry, _, _ = _expose_cli_windows(self.paths, dry_run=True, win_env_ops=ops)
        self.assertEqual(len(acts_dry), 1)
        self.assertEqual(state["writes"], 0)
        self.assertEqual(state["broadcasts"], 0)

        # real expose writes and broadcasts once
        acts, _, _ = _expose_cli_windows(self.paths, dry_run=False, win_env_ops=ops)
        self.assertEqual(len(acts), 1)
        self.assertIn(str(self.paths.bin_dir), state["val"])
        self.assertEqual(state["writes"], 1)
        self.assertEqual(state["broadcasts"], 1)

        # 2nd expose is idempotent
        acts2, _, _ = _expose_cli_windows(self.paths, dry_run=False, win_env_ops=ops)
        self.assertEqual(acts2, [])
        self.assertEqual(state["writes"], 1)
        self.assertEqual(state["broadcasts"], 1)

        # remove prunes and broadcasts
        rem = _remove_cli_windows(self.paths, dry_run=False, win_env_ops=ops)
        self.assertEqual(len(rem), 1)
        self.assertEqual(state["val"], r"C:\Tools")
        self.assertEqual(state["writes"], 2)
        self.assertEqual(state["broadcasts"], 2)


if __name__ == "__main__":
    unittest.main()
