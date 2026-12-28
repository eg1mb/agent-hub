"""Tests for setup / status / remove idempotency, safety backups, broken JSON abort, and allowlist visibility."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.config import load_config, save_config
from agent_hub.hooks_mgr import (
    _expose_cli_windows,
    _merge_windows_user_path,
    _prune_windows_user_path,
    _remove_cli_windows,
    add_allowlist,
    add_profile,
    add_profile_interactive,
    collect_status,
    default_profile_alias,
    remove_hub,
    remove_profile,
    scan_profile_candidates,
    setup_hub,
)
from agent_hub.models import ProfileEntry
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

        # Pre-populate realistic Claude, Codex, and agy config files with non-hub settings & existing hooks
        (self.fake_home / ".claude").mkdir()
        (self.fake_home / ".claude" / "settings.json").write_text(
            json.dumps({
                "model": "claude-sonnet",
                "hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": "custom-tool hook session"}]}],
                    "Stop": [{"hooks": [{"type": "command", "command": "legacy_custom_stop.py"}]}],
                },
            }),
            encoding="utf-8",
        )
        (self.fake_home / ".codex").mkdir()
        (self.fake_home / ".codex" / "hooks.json").write_text(
            json.dumps({
                "hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": "custom-tool codex start"}]}],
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
        self.assertNotIn("trust_state", st["profiles"][1])  # codex
        self.assertNotIn("has_strict_error", st)
        self.assertTrue(st["profiles"][2]["read_allow_rule"])  # agy

        # Remove cleans ONLY agent-hub items while keeping existing SessionStart, legacy stop, model, and other agy rules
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

    def test_profile_add_and_remove_sync_hooks_atomically(self) -> None:
        setup_hub(self.paths, non_interactive=True, home_dir=self.fake_home)
        work_dir = self.fake_home / ".claude-work"
        work_settings = work_dir / "settings.json"
        self.assertFalse(work_settings.exists())

        env = {
            "PATH": os.environ.get("PATH", ""),
            "AGENT_HUB_HOME": str(self.hub_home),
            "PYTHONPATH": str(SRC_DIR),
        }
        # `profile add` installs hook immediately without needing a separate `setup`
        proc_add = subprocess.run(
            [sys.executable, "-m", "agent_hub", "profile", "add", "claude", str(work_dir), "--name", "work"],
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(proc_add.returncode, 0, msg=proc_add.stderr)
        self.assertTrue(work_settings.is_file())
        self.assertIn("agent-hub", work_settings.read_text(encoding="utf-8"))

        # `profile remove` (by path, no --remove-hook flag) removes hook and config entry
        proc_rm = subprocess.run(
            [sys.executable, "-m", "agent_hub", "profile", "remove", "claude", str(work_dir)],
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(proc_rm.returncode, 0, msg=proc_rm.stderr)
        after = json.loads(work_settings.read_text(encoding="utf-8"))
        self.assertNotIn("Stop", after.get("hooks", {}))
        st = collect_status(self.paths, home_dir=self.fake_home)
        self.assertFalse(any(p["name"] == "work" for p in st["profiles"]))

    def test_profile_add_edge_cases_missing_dir_and_broken_json(self) -> None:
        setup_hub(self.paths, non_interactive=True, home_dir=self.fake_home)

        # 1) Non-existent directory -> raises ValueError, does NOT create dir or add to config
        typo_dir = self.fake_home / ".claude-persnal"
        with self.assertRaises(ValueError):
            add_profile(self.paths, "claude", str(typo_dir), name="persnal", home_dir=self.fake_home)
        self.assertFalse(typo_dir.exists())
        st1 = collect_status(self.paths, home_dir=self.fake_home)
        self.assertFalse(any(p["name"] == "persnal" for p in st1["profiles"]))

        # 2) Existing dir with broken JSON -> aborts before saving config.json or modifying target
        broken_dir = self.fake_home / ".claude-broken"
        broken_dir.mkdir()
        broken_settings = broken_dir / "settings.json"
        broken_settings.write_text("{broken json", encoding="utf-8")
        with self.assertRaises(ValueError):
            add_profile(self.paths, "claude", str(broken_dir), name="broken", home_dir=self.fake_home)
        self.assertEqual(broken_settings.read_text(encoding="utf-8"), "{broken json")
        st2 = collect_status(self.paths, home_dir=self.fake_home)
        self.assertFalse(any(p["name"] == "broken" for p in st2["profiles"]))

        # 4) Running `profile add` before `setup` (bin/agent-hub missing) emits warning only
        fresh_hub = self.root / "fresh_hub"
        fresh_prof = self.fake_home / ".claude-fresh"
        fresh_prof.mkdir()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "AGENT_HUB_HOME": str(fresh_hub),
            "PYTHONPATH": str(SRC_DIR),
        }
        proc = subprocess.run(
            [sys.executable, "-m", "agent_hub", "profile", "add", "claude", str(fresh_prof), "--name", "fresh"],
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("run `hub setup` first", proc.stderr)
        self.assertFalse((fresh_hub / "bin" / "agent-hub").exists())

    def test_profile_remove_edge_cases_deleted_dir_and_broken_json_option_a(self) -> None:
        setup_hub(self.paths, non_interactive=True, home_dir=self.fake_home)
        work_dir = self.fake_home / ".claude-work"
        add_profile(self.paths, "claude", str(work_dir), name="work", home_dir=self.fake_home)

        # 3-A) Broken JSON in target file -> abort without removing profile from config.json
        work_settings = work_dir / "settings.json"
        work_settings.write_text("{malformed,", encoding="utf-8")
        with self.assertRaises(ValueError):
            remove_profile(self.paths, "claude", "work", home_dir=self.fake_home)
        self.assertEqual(work_settings.read_text(encoding="utf-8"), "{malformed,")
        st_still = collect_status(self.paths, home_dir=self.fake_home)
        self.assertTrue(any(p["name"] == "work" for p in st_still["profiles"]))

        # 3-B) Deleted profile directory -> cleanly removes profile from config.json without error
        shutil.rmtree(work_dir)
        ok = remove_profile(self.paths, "claude", "work", home_dir=self.fake_home)
        self.assertTrue(ok)
        st_after = collect_status(self.paths, home_dir=self.fake_home)
        self.assertFalse(any(p["name"] == "work" for p in st_after["profiles"]))

    def test_default_profile_alias_prefix_stripping_rules(self) -> None:
        cases = [
            ("claude", "~/.claude", "default"),
            ("claude", "~/.claude-personal", "personal"),
            ("claude", "~/.claude_work", "work"),
            ("claude", "~/.claude.biz", "biz"),
            ("claude", "~/.claudeWork", "Work"),
            ("claude", "~/.claude2", "2"),
            ("claude", "~/.claude-work-", "work"),
            ("claude", "~/.claude-work-2", "work-2"),
            ("claude", "~/.claude---", "claude---"),
            ("claude", "~/claude-work", "work"),
            ("codex", "~/.codex", "default"),
            ("codex", "~/.codex_biz_", "biz"),
            ("agy", "~/.gemini/config", "default"),
        ]
        for agent, raw_path, expected in cases:
            with self.subTest(agent=agent, raw_path=raw_path):
                self.assertEqual(default_profile_alias(agent, raw_path, home_dir=self.fake_home), expected)

    def test_profile_path_whitelist_and_duplicate_alias_guards(self) -> None:
        setup_hub(self.paths, non_interactive=True, home_dir=self.fake_home)

        # Cross-agent anti-patterns are blocked before creating any hook file
        with self.assertRaises(ValueError):
            add_profile(self.paths, "agy", str(self.fake_home / ".claude"), home_dir=self.fake_home)
        self.assertFalse((self.fake_home / ".claude" / "hooks.json").exists())

        with self.assertRaises(ValueError):
            add_profile(self.paths, "codex", str(self.fake_home / ".claude-work"), home_dir=self.fake_home)
        self.assertFalse((self.fake_home / ".claude-work" / "hooks.json").exists())

        random_dir = self.fake_home / "random-dir"
        random_dir.mkdir()
        with self.assertRaises(ValueError):
            add_profile(self.paths, "claude", str(random_dir), home_dir=self.fake_home)
        self.assertFalse((random_dir / "settings.json").exists())

        # Duplicate alias within same agent is blocked BEFORE writing hook to second dir
        work_a = self.fake_home / ".claude-work"
        work_b = self.fake_home / ".claude-work-b"
        work_b.mkdir()
        p_a = add_profile(self.paths, "claude", str(work_a), home_dir=self.fake_home)
        self.assertEqual(p_a.name, "work")
        with self.assertRaises(ValueError):
            add_profile(self.paths, "claude", str(work_b), name="work", home_dir=self.fake_home)
        self.assertFalse((work_b / "settings.json").exists())

        # Same alias across DIFFERENT agents (claude:work and codex:work) IS allowed
        codex_work = self.fake_home / ".codex-work"
        codex_work.mkdir()
        p_codex = add_profile(self.paths, "codex", str(codex_work), home_dir=self.fake_home)
        self.assertEqual(p_codex.name, "work")

        # Ambiguous pre-existing duplicate alias blocks bulk removal by name, succeeds by exact path
        cfg = load_config(self.paths)
        cfg.profiles.append(ProfileEntry(agent="claude", name="work", path=str(work_b), enabled=True))
        save_config(self.paths, cfg)
        with self.assertRaises(ValueError) as ctx:
            remove_profile(self.paths, "claude", "work", home_dir=self.fake_home)
        self.assertIn("ambiguous", str(ctx.exception))
        self.assertTrue(remove_profile(self.paths, "claude", str(work_b), home_dir=self.fake_home))

    def test_first_setup_skips_missing_defaults_agy_symmetric_remove_and_interactive_add(self) -> None:
        # Remove ~/.codex BEFORE first-time setup -> setup must NOT create or register codex
        shutil.rmtree(self.fake_home / ".codex")
        setup_hub(self.paths, non_interactive=True, home_dir=self.fake_home)
        self.assertFalse((self.fake_home / ".codex").exists())
        st1 = collect_status(self.paths, home_dir=self.fake_home)
        self.assertFalse(any(p["agent"] == "codex" for p in st1["profiles"]))
        self.assertTrue(any(p["agent"] == "agy" for p in st1["profiles"]))

        # Removing agy:default symmetrically removes BOTH Stop hook and global read_file allow rule
        agy_settings_path = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"
        self.assertTrue(any("read_file(" in r for r in json.loads(agy_settings_path.read_text(encoding="utf-8"))["permissions"]["allow"]))
        self.assertTrue(remove_profile(self.paths, "agy", "default", home_dir=self.fake_home))
        agy_hooks = json.loads((self.fake_home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
        self.assertNotIn("agent-hub", agy_hooks)
        agy_allow = json.loads(agy_settings_path.read_text(encoding="utf-8"))["permissions"]["allow"]
        self.assertEqual(agy_allow, ["read_file(/tmp/other)"])

        # Re-running setup does NOT re-add removed agy profile
        setup_hub(self.paths, non_interactive=True, home_dir=self.fake_home)
        st2 = collect_status(self.paths, home_dir=self.fake_home)
        self.assertFalse(any(p["agent"] == "agy" for p in st2["profiles"]))

        # Interactive `profile add` scans unregistered candidates (.claude-work and agy) and installs on selection
        prompts_iter = iter(["1", ""])  # pick #1 (.claude-work) and keep default alias "work"
        lines: list[str] = []
        added = add_profile_interactive(
            self.paths,
            input_fn=lambda _: next(prompts_iter),
            output_fn=lines.append,
            home_dir=self.fake_home,
        )
        assert added is not None
        self.assertEqual(added.agent, "claude")
        self.assertEqual(added.name, "work")
        self.assertTrue((self.fake_home / ".claude-work" / "settings.json").is_file())
        self.assertTrue(any("agy:default" in ln for ln in lines), msg=lines)

        # Later creating ~/.codex and adding it via `add_profile` works cleanly with default alias
        (self.fake_home / ".codex").mkdir()
        added_codex = add_profile(self.paths, "codex", "~/.codex", home_dir=self.fake_home)
        self.assertEqual(added_codex.name, "default")
        self.assertTrue((self.fake_home / ".codex" / "hooks.json").is_file())

    def test_first_setup_with_agent_filter_registers_only_selected_agent(self) -> None:
        res = setup_hub(self.paths, non_interactive=True, agent_filter="claude", home_dir=self.fake_home)
        st = collect_status(self.paths, home_dir=self.fake_home)
        self.assertEqual([(p["agent"], p["name"]) for p in st["profiles"]], [("claude", "default")])
        self.assertFalse(any("codex:" in w or "agy:" in w for w in res["warnings"]))
        # Codex and agy hooks were NOT installed
        codex_hooks = json.loads((self.fake_home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
        self.assertNotIn("Stop", codex_hooks.get("hooks", {}))
        self.assertFalse((self.fake_home / ".gemini" / "config" / "hooks.json").exists())

    def test_status_warns_only_for_missing_custom_profile_not_default_or_env(self) -> None:
        setup_hub(self.paths, non_interactive=True, home_dir=self.fake_home)
        # Remove default ~/.codex dir -> should NOT emit missing profile warning
        shutil.rmtree(self.fake_home / ".codex")
        # Add a custom profile while it exists, then delete the dir -> SHOULD emit cleanup warning
        ghost_dir = self.fake_home / ".claude-ghost"
        ghost_dir.mkdir()
        add_profile(self.paths, "claude", str(ghost_dir), name="ghost", home_dir=self.fake_home)
        shutil.rmtree(ghost_dir)

        prev_env = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.fake_home / ".claude-unregistered")
        try:
            st = collect_status(self.paths, home_dir=self.fake_home)
        finally:
            if prev_env is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = prev_env

        self.assertFalse(any("codex:default" in w and "does not exist" in w for w in st["warnings"]))
        self.assertFalse(any("not in registered profiles" in w for w in st["warnings"]))
        self.assertTrue(
            any("profile claude:ghost path does not exist" in w and "hub profile remove claude ghost" in w for w in st["warnings"]),
            msg=st["warnings"],
        )

    def test_status_handles_sandbox_permission_errors_without_false_missing(self) -> None:
        setup_hub(self.paths, non_interactive=True, home_dir=self.fake_home)
        token_file = self.fake_home / "notion_token.txt"
        token_file.write_text("ntn_secret_value_123456", encoding="utf-8")
        cfg = load_config(self.paths)
        cfg.notion["data_source_id"] = "aaaabbbbccccddddeeeeffff00001111"
        cfg.notion["token_path"] = str(token_file)
        save_config(self.paths, cfg)
        blocked_ws = self.fake_home / "blocked-ws"
        blocked_ws.mkdir()
        add_allowlist(self.paths, str(blocked_ws), mode="prefix")
        blocked_prof = self.fake_home / ".claude-work"
        add_profile(self.paths, "claude", str(blocked_prof), name="work")

        blocked_targets = {
            token_file.resolve(),
            blocked_ws.resolve(),
            blocked_prof.resolve(),
            (blocked_prof / "settings.json").resolve(),
            (self.fake_home / ".claude" / "settings.json").resolve(),
            (self.fake_home / ".gemini" / "antigravity-cli" / "settings.json").resolve(),
        }
        orig_stat = Path.stat

        def guarded_stat(path_self: Path, *args, **kwargs):
            if path_self.resolve(strict=False) in blocked_targets:
                raise PermissionError(1, "Operation not permitted", str(path_self))
            return orig_stat(path_self, *args, **kwargs)

        with patch.object(Path, "stat", autospec=True, side_effect=guarded_stat):
            st = collect_status(self.paths, home_dir=self.fake_home)

        self.assertEqual(st["default_db_status"], "inaccessible")
        self.assertTrue(any("allowlist path inaccessible" in w for w in st["warnings"]), msg=st["warnings"])
        self.assertFalse(any("allowlist path does not exist" in w for w in st["warnings"]), msg=st["warnings"])
        self.assertTrue(any("profile claude:work path inaccessible" in w for w in st["warnings"]), msg=st["warnings"])
        self.assertFalse(any("hub profile remove claude work" in w for w in st["warnings"]), msg=st["warnings"])

        claude_def = next(p for p in st["profiles"] if p["agent"] == "claude" and p["name"] == "default")
        self.assertIsNone(claude_def["registered"])
        self.assertTrue(claude_def.get("inaccessible"))
        agy_def = next(p for p in st["profiles"] if p["agent"] == "agy" and p["name"] == "default")
        self.assertIsNone(agy_def["read_allow_rule"])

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
