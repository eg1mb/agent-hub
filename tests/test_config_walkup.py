"""Tests for config walk-up (.git stop, home boundary, fail-closed) and Option 2 allowlist."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_hub.config import load_config, resolve_target, save_config, validate_data_source_id
from agent_hub.models import AllowlistEntry, HubConfig
from agent_hub.paths import HubPaths


class TestConfigWalkupAndAllowlist(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir()
        self.paths = HubPaths.from_env(self.fake_home / ".agent-hub")
        self.paths.home.mkdir(parents=True)
        # Default valid data source (configured in config.json notion.data_source_id)
        self.default_ds = "11112222333344445555666677778888"

    def _cfg_with_default_ds(self) -> HubConfig:
        cfg = HubConfig.default()
        cfg.notion["data_source_id"] = self.default_ds
        return cfg

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_validate_data_source_id_normalization(self) -> None:
        self.assertEqual(
            validate_data_source_id("AAAABBBB-CCCC-DDDD-EEEE-FFFF00001111"),
            "aaaabbbbccccddddeeeeffff00001111",
        )
        with self.assertRaises(ValueError):
            validate_data_source_id("not-a-ds-id")

    def test_git_root_and_stop_before_outer_config(self) -> None:
        outer = self.fake_home / "outer"
        outer.mkdir()
        (outer / ".notion-logger.json").write_text(
            json.dumps({"data_source_id": "aaaa" * 8}),
            encoding="utf-8",
        )
        repo = outer / "my-repo"
        (repo / ".git").mkdir(parents=True)
        sub = repo / "src" / "pkg"
        sub.mkdir(parents=True)

        cfg = self._cfg_with_default_ds()
        cfg.default_db_allowlist = [AllowlistEntry(path=str(outer), mode="prefix")]
        res = resolve_target(sub, cfg, self.paths, home_dir=self.fake_home)
        self.assertTrue(res.allowed)
        self.assertEqual(res.project_root, str(repo.resolve()))
        # Stopped at .git -> must NOT pick up outer/.notion-logger.json
        self.assertEqual(res.notion_target.source, "default")
        self.assertEqual(res.notion_target.data_source_id, self.default_ds)

    def test_non_git_subfolder_finds_parent_notion_config(self) -> None:
        ws = self.fake_home / "my-workspace"
        sub = ws / "sub" / "a"
        sub.mkdir(parents=True)
        repo_ds = "99998888777766665555444433332222"
        (ws / ".notion-logger.json").write_text(
            json.dumps({"data_source_id": repo_ds, "project_name": "MyWorkspace"}),
            encoding="utf-8",
        )
        cfg = HubConfig.default()
        res = resolve_target(sub, cfg, self.paths, home_dir=self.fake_home)
        self.assertTrue(res.allowed)
        self.assertEqual(res.project_root, str(ws.resolve()))
        self.assertEqual(res.project_name, "MyWorkspace")
        self.assertEqual(res.notion_target.source, "repo")
        self.assertEqual(res.notion_target.data_source_id, repo_ds)

    def test_home_and_hub_home_boundary_not_scanned(self) -> None:
        # Stray file directly under home must never be treated as a repo config
        (self.fake_home / ".notion-logger.json").write_text(
            json.dumps({"data_source_id": "aaaa" * 8}),
            encoding="utf-8",
        )
        work = self.fake_home / "misc"
        work.mkdir()
        cfg = self._cfg_with_default_ds()
        cfg.default_db_allowlist = [AllowlistEntry(path=str(work), mode="prefix")]
        res = resolve_target(work, cfg, self.paths, home_dir=self.fake_home)
        self.assertTrue(res.allowed)
        self.assertEqual(res.notion_target.source, "default")
        self.assertEqual(res.notion_target.data_source_id, self.default_ds)

    def test_broken_repo_config_fails_closed_no_default_fallback(self) -> None:
        repo = self.fake_home / "broken-proj"
        repo.mkdir()
        (repo / ".notion-logger.json").write_text("{broken json", encoding="utf-8")
        cfg = HubConfig.default()
        cfg.default_db_allowlist = [AllowlistEntry(path=str(self.fake_home), mode="prefix")]

        res = resolve_target(repo, cfg, self.paths, home_dir=self.fake_home)
        self.assertTrue(res.allowed)
        self.assertEqual(res.notion_target.source, "error")
        self.assertEqual(res.notion_target.data_source_id, "")

        # Invalid data_source_id also fails closed
        (repo / ".notion-logger.json").write_text(json.dumps({"data_source_id": "123"}), encoding="utf-8")
        res2 = resolve_target(repo, cfg, self.paths, home_dir=self.fake_home)
        self.assertEqual(res2.notion_target.source, "error")
        self.assertEqual(res2.notion_target.data_source_id, "")

        # Legacy database_id fails closed with clear migration message
        (repo / ".notion-logger.json").write_text(
            json.dumps({"database_id": "aaaa" * 8}),
            encoding="utf-8",
        )
        res3 = resolve_target(repo, cfg, self.paths, home_dir=self.fake_home)
        self.assertEqual(res3.notion_target.source, "error")
        self.assertIn("data_source_id", res3.notion_target.error)

    def test_option2_allowlist_prefix_exact_and_skip(self) -> None:
        ws = self.fake_home / "workspaces"
        proj = ws / "app"
        nested = proj / "nested"
        outside = self.root / "tmp_noise"
        nested.mkdir(parents=True)
        outside.mkdir(parents=True)

        cfg = HubConfig.default()
        cfg.default_db_allowlist = [
            AllowlistEntry(path=str(ws / "exact_only"), mode="exact"),
            AllowlistEntry(path=str(proj), mode="prefix"),
        ]
        exact_dir = ws / "exact_only"
        exact_child = exact_dir / "child"
        exact_child.mkdir(parents=True)

        self.assertTrue(resolve_target(exact_dir, cfg, self.paths, home_dir=self.fake_home).allowed)
        self.assertFalse(resolve_target(exact_child, cfg, self.paths, home_dir=self.fake_home).allowed)
        self.assertTrue(resolve_target(nested, cfg, self.paths, home_dir=self.fake_home).allowed)
        self.assertFalse(resolve_target(outside, cfg, self.paths, home_dir=self.fake_home).allowed)

    def test_source_none_conditions(self) -> None:
        # 1) repo config explicitly disabled
        proj = self.fake_home / "disabled-repo"
        proj.mkdir()
        (proj / ".notion-logger.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")
        cfg = HubConfig.default()
        res1 = resolve_target(proj, cfg, self.paths, home_dir=self.fake_home)
        self.assertTrue(res1.allowed)
        self.assertEqual(res1.notion_target.source, "none")

        # 2) allowlist matched, default notion.data_source_id empty -> source="none"
        proj2 = self.fake_home / "allowed-no-default"
        proj2.mkdir()
        cfg.notion["data_source_id"] = ""
        cfg.default_db_allowlist = [AllowlistEntry(path=str(proj2), mode="prefix")]
        res2 = resolve_target(proj2, cfg, self.paths, home_dir=self.fake_home)
        self.assertTrue(res2.allowed)
        self.assertEqual(res2.notion_target.source, "none")

        # 3) invalid default notion.data_source_id -> source="error"
        cfg.notion["data_source_id"] = "bad-id"
        res3 = resolve_target(proj2, cfg, self.paths, home_dir=self.fake_home)
        self.assertEqual(res3.notion_target.source, "error")

    def test_save_and_load_config_preserves_missing_defaults(self) -> None:
        cfg = HubConfig.default()
        cfg.default_db_allowlist = [AllowlistEntry(path=str(self.fake_home / "ws"), mode="prefix")]
        save_config(self.paths, cfg)
        loaded = load_config(self.paths)
        self.assertEqual(len(loaded.default_db_allowlist), 1)
        self.assertEqual(
            loaded.summary,
            {"enabled": True, "agent": "agy", "model": "", "effort": "", "timeout_sec": 90},
        )
        self.assertEqual(loaded.notion["data_source_id"], "")
        self.assertNotIn("api_version", loaded.notion)
        self.assertNotIn("worker", loaded.to_dict())

        # Legacy config fields are migrated or cleanly stripped on load
        raw = json.loads(self.paths.config_file.read_text(encoding="utf-8"))
        raw["default_notion_config"] = ".notion-logger.json"
        raw["notion"]["api_version"] = "2022-06-28"
        raw["summary"] = {
            "enabled": True,
            "model": "gemini-4-hydrogen-medium",
            "print_timeout": "60s",
            "worker_timeout_sec": 120,
            "max_prompt_chars": 3000,
            "max_response_head_chars": 2000,
            "max_response_tail_chars": 2000,
            "max_actions_in_prompt": 30,
            "isolate_cwd": False,
            "disable_tools": False,
            "max_retries": 5,
            "retry_backoff_sec": [30, 120],
        }
        raw["worker"] = {"max_retries": 5, "retry_backoff_sec": [30, 120], "max_actions_in_log": 50}
        self.paths.config_file.write_text(json.dumps(raw), encoding="utf-8")
        reloaded = load_config(self.paths)
        self.assertNotIn("default_notion_config", reloaded.to_dict())
        self.assertNotIn("api_version", reloaded.notion)
        self.assertNotIn("worker", reloaded.to_dict())
        self.assertEqual(
            reloaded.summary,
            {
                "enabled": True,
                "agent": "agy",
                "model": "gemini-4-hydrogen-medium",
                "effort": "",
                "timeout_sec": 120,
            },
        )


if __name__ == "__main__":
    unittest.main()
