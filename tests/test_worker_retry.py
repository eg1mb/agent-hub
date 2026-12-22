"""Tests for summarizer isolation, mock Notion server, 3 toggles, dedup, 429, fallback PATCH, and sync."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from agent_hub.models import HubConfig, NotionSyncState, NotionTarget, RawTurn, SummaryBlock, TurnRecord
from agent_hub.notion_client import NotionClient
from agent_hub.paths import HubPaths
from agent_hub.store import read_turn, save_turn
from agent_hub.summarizer import SUMMARY_DENY_RULES, SummaryResult, summarize_turn
from agent_hub.worker import run_worker, sync_turns

KST = timezone(timedelta(hours=9))


class MockNotionState:
    """Thread-safe stateful mock Notion REST backend."""

    def __init__(self, db_id: str) -> None:
        self.db_id = db_id
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.pages: dict[str, dict[str, Any]] = {}
        self.children: dict[str, list[dict[str, Any]]] = {}
        self.blocks: dict[str, dict[str, Any]] = {}
        self.next_id = 1
        self.force_429_once: int = 0
        self.fail_patch_once_after_append: bool = False
        self.has_agent_prop: bool = True

    def handle(self, method: str, path: str, body: bytes | None) -> tuple[int, dict[str, str], bytes]:
        payload = json.loads(body.decode("utf-8")) if body else None
        clean_path = path.split("?", 1)[0]
        with self.lock:
            self.requests.append((method, clean_path, payload))

            if self.force_429_once > 0:
                sec = self.force_429_once
                self.force_429_once = 0
                return 429, {"Retry-After": str(sec)}, json.dumps({"message": "rate limited"}).encode("utf-8")

            if method == "GET" and clean_path == f"/databases/{self.db_id}":
                props: dict[str, Any] = {
                    "작업": {"type": "title"},
                    "프로젝트": {"type": "select"},
                    "날짜": {"type": "date"},
                    "세션 ID": {"type": "rich_text"},
                    "상위 항목": {"type": "relation"},
                }
                if self.has_agent_prop:
                    props["에이전트"] = {"type": "select"}
                return 200, {}, json.dumps({"id": self.db_id, "properties": props}).encode("utf-8")

            if method == "POST" and clean_path == "/pages":
                pid = f"page-{self.next_id}"
                self.next_id += 1
                self.pages[pid] = payload or {}
                self.children[pid] = []
                return 200, {}, json.dumps({"id": pid}).encode("utf-8")

            if method == "PATCH" and clean_path.startswith("/pages/"):
                pid = clean_path.rsplit("/", 1)[-1]
                if pid in self.pages and isinstance(payload, dict):
                    self.pages[pid]["properties"].update(payload.get("properties") or {})
                return 200, {}, json.dumps({"id": pid}).encode("utf-8")

            if method == "GET" and clean_path.startswith("/blocks/") and clean_path.endswith("/children"):
                blk_id = clean_path.split("/")[2]
                return 200, {}, json.dumps({"results": self.children.get(blk_id, [])}).encode("utf-8")

            if method == "PATCH" and clean_path.startswith("/blocks/") and clean_path.endswith("/children"):
                blk_id = clean_path.split("/")[2]
                created: list[dict[str, Any]] = []
                for blk in (payload or {}).get("children", []):
                    bid = f"blk-{self.next_id}"
                    self.next_id += 1
                    stored = {"id": bid, **blk}
                    self.blocks[bid] = stored
                    self.children.setdefault(blk_id, []).append(stored)
                    created.append(stored)
                if self.fail_patch_once_after_append:
                    self.fail_patch_once_after_append = False
                    return 502, {}, json.dumps({"message": "simulated timeout after commit"}).encode("utf-8")
                return 200, {}, json.dumps({"results": created}).encode("utf-8")

            if method == "PATCH" and clean_path.startswith("/blocks/"):
                bid = clean_path.split("/")[2]
                if bid in self.blocks and isinstance(payload, dict):
                    self.blocks[bid].update(payload)
                return 200, {}, json.dumps({"id": bid}).encode("utf-8")

            return 404, {}, json.dumps({"message": f"not found: {method} {clean_path}"}).encode("utf-8")


def _make_client(state: MockNotionState) -> tuple[NotionClient, HTTPServer | None]:
    """Use a real loopback HTTPServer if allowed, else an identical in-process HTTP transport."""
    try:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else None
                code, hdrs, resp_bytes = state.handle(method, self.path, raw)
                self.send_response(code)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(resp_bytes)

            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

            def do_PATCH(self) -> None:
                self._dispatch("PATCH")

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        host, port = srv.server_address
        # Probe whether outbound loopback sockets are allowed (sandbox blocks urllib connect)
        try:
            urllib.request.urlopen(f"http://{host}:{port}/__probe__", timeout=1)
        except urllib.error.HTTPError:
            # 404 means socket connect succeeded!
            return NotionClient(base_url=f"http://{host}:{port}"), srv
        except Exception:
            srv.shutdown()
            srv.server_close()
            raise OSError("loopback HTTP client blocked by sandbox")
        return NotionClient(base_url=f"http://{host}:{port}"), srv
    except OSError:
        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout_sec: int,
        ) -> tuple[int, dict[str, str], bytes]:
            if "/v1/" in url:
                path = "/" + url.split("/v1/", 1)[-1]
            else:
                path = "/" + url.split("://", 1)[-1].split("/", 1)[-1]
            code, hdrs, resp_bytes = state.handle(method, path, body)
            return code, {k.lower(): v for k, v in hdrs.items()}, resp_bytes

        return NotionClient(base_url="https://mock.local/v1", transport=transport), None


class TestWorkerRetryAndNotion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = HubPaths.from_env(self.root / "hub")
        self.db_id = "1234567890abcdef1234567890abcdef"
        self.token_file = self.root / "mock_token.txt"
        self.token_file.write_text("mock_secret_token_value_12345\n", encoding="utf-8")
        self.work_dir = self.root / "my-proj"
        self.work_dir.mkdir()
        (self.work_dir / ".notion-logger.json").write_text(
            json.dumps({"database_id": self.db_id, "token_path": str(self.token_file), "enabled": True}),
            encoding="utf-8",
        )
        self.state = MockNotionState(self.db_id)
        self.client, self.srv = _make_client(self.state)

    def tearDown(self) -> None:
        if self.srv is not None:
            self.srv.shutdown()
            self.srv.server_close()
        self.tmp.cleanup()

    def _make_turn(self, suffix: str = "1", *, status: str = "pending") -> tuple[Path, TurnRecord]:
        t = TurnRecord(
            schema_version=1,
            turn_key=f"20261218T101500_agy_key{suffix}",
            dedup_key=f"agy:sess-1:0:{suffix}",
            agent="agy",
            profile="default",
            session_id="sess-1",
            turn_id="0",
            response_id=suffix,
            is_subagent=False,
            agent_meta={
                "root_conversation_id": "sess-1",
                "fully_idle": True,
                "termination_reason": "NO_TOOL_CALL",
            },
            cwd=str(self.work_dir),
            project_root=str(self.work_dir),
            project="my-proj",
            rex_block="",
            occurred_at="2026-12-18T10:15:00+09:00",
            occurred_date="2026-12-18",
            occurred_time="10:15",
            notion_target=NotionTarget(
                source="repo",
                config_path=str(self.work_dir / ".notion-logger.json"),
                database_id=self.db_id,
                token_path=str(self.token_file),
            ),
            raw=RawTurn(
                prompt="Please review token ntn_secret999999999999",
                response="Done updating",
                actions=["edit_file: /tmp/a.py"],
            ),
            summary=SummaryBlock(status=status),
            notion=NotionSyncState(status="pending"),
        )
        return save_turn(self.paths, t), t

    def test_summarizer_isolation_settings_and_child_only_skip(self) -> None:
        _, turn = self._make_turn()
        cfg = HubConfig.default()
        captured: dict[str, Any] = {}

        def fake_runner(cmd: list[str], cwd: str, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            captured["child_skip"] = env.get("AGENT_HUB_SKIP")
            captured["prompt_mask_ok"] = "ntn_secret999999999999" not in cmd[-1]
            # Verify temp --settings file contains all 6 verified deny rules
            settings_idx = cmd.index("--settings") + 1
            captured["settings"] = json.loads(Path(cmd[settings_idx]).read_text(encoding="utf-8"))
            out = json.dumps({
                "conversation_id": "sum-conv-123",
                "structured_output": {
                    "title": "토큰 마스킹 개선",
                    "turn": "비밀값을 마스킹하고 테스트를 통과함.",
                    "decisions": ["표준 라이브러리만 사용"],
                    "handoff": "전환 준비 완료",
                },
            })
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        prev_skip = os.environ.get("AGENT_HUB_SKIP")
        res = summarize_turn(turn, cfg, runner=fake_runner, agy_bin="/usr/local/bin/agy")
        self.assertEqual(os.environ.get("AGENT_HUB_SKIP"), prev_skip)
        self.assertEqual(captured["child_skip"], "1")
        self.assertNotEqual(captured["cwd"], str(self.work_dir))
        self.assertTrue(captured["prompt_mask_ok"])
        self.assertEqual(captured["settings"]["permissions"]["deny"], SUMMARY_DENY_RULES)
        self.assertEqual(res.agy_conversation_id, "sum-conv-123")
        self.assertEqual(res.title, "토큰 마스킹 개선")

    def test_single_request_toggles_agent_prop_toggle_and_dedup(self) -> None:
        fpath, _ = self._make_turn("a")
        cfg = HubConfig.default()  # write_agent_property is False by default

        def fake_sum(t: TurnRecord, c: HubConfig, cur_title: str) -> SummaryResult:
            return SummaryResult(
                title="허브 구현",
                turn="단일 요청으로 토글 3종을 전송함.",
                decisions=["결정 1"],
                handoff="핸드오프 메모",
                agy_conversation_id="c-1",
            )

        # Simulate server committing block then dropping response before turn_block_id saved
        self.state.fail_patch_once_after_append = True
        st1 = run_worker(
            self.paths,
            cfg=cfg,
            summarize_fn=fake_sum,
            notion_client=self.client,
            now_fn=lambda: datetime(2026, 12, 18, 10, 20, 0, tzinfo=KST),
        )
        self.assertEqual(st1["retry_wait"], 1)
        t_mid = read_turn(fpath)
        assert t_mid is not None
        self.assertEqual(t_mid.notion.status, "retry_wait")

        # Next run with ignore_backoff=True should find existing bullet and NOT duplicate!
        st2 = run_worker(
            self.paths,
            cfg=cfg,
            summarize_fn=fake_sum,
            notion_client=self.client,
            now_fn=lambda: datetime(2026, 12, 18, 10, 25, 0, tzinfo=KST),
            ignore_backoff=True,
        )
        self.assertEqual(st2["synced"], 1)
        t_done = read_turn(fpath)
        assert t_done is not None
        self.assertEqual(t_done.notion.status, "synced")
        self.assertTrue(t_done.notion.turn_block_id)

        # Verify no duplicate bullets under day_page_id and no redundant heading_3 on first turn
        day_children = self.state.children[t_done.notion.day_page_id]
        headings = [b for b in day_children if b["type"] == "heading_3"]
        self.assertEqual(len(headings), 0)
        bullets = [b for b in day_children if b["type"] == "bulleted_list_item"]
        self.assertEqual(len(bullets), 1)
        toggles = bullets[0]["bulleted_list_item"]["children"]
        self.assertEqual(len(toggles), 3)
        # Ensure parent row has NO date, child row has occurred_date and clean title, and 에이전트 omitted
        parent_page = self.state.pages[t_done.notion.parent_page_id]
        day_page = self.state.pages[t_done.notion.day_page_id]
        self.assertNotIn("날짜", parent_page["properties"])
        self.assertNotIn("에이전트", parent_page["properties"])
        self.assertEqual(day_page["properties"]["날짜"], {"date": {"start": "2026-12-18"}})
        self.assertEqual(day_page["properties"]["작업"]["title"][0]["text"]["content"], "허브 구현")

    def test_rate_limit_429_and_fallback_recovery_patch(self) -> None:
        fpath, _ = self._make_turn("b")
        cfg = HubConfig.default()
        cfg.summary["max_retries"] = 1

        def fail_sum(t: TurnRecord, c: HubConfig, cur_title: str) -> SummaryResult:
            raise RuntimeError("boom")

        # 1) Summary fails -> fallback synced after Retry-After 429
        self.state.force_429_once = 45
        ref_t0 = datetime(2026, 12, 18, 11, 0, 0, tzinfo=KST)
        run_worker(self.paths, cfg=cfg, summarize_fn=fail_sum, notion_client=self.client, now_fn=lambda: ref_t0)
        t1 = read_turn(fpath)
        assert t1 is not None
        self.assertEqual(t1.summary.status, "failed")
        self.assertEqual(t1.notion.status, "retry_wait")
        self.assertEqual(t1.notion.next_retry_at, (ref_t0 + timedelta(seconds=45)).isoformat(timespec="seconds"))

        # Retry at t0+50s -> fallback bullet synced to Notion
        run_worker(
            self.paths,
            cfg=cfg,
            summarize_fn=fail_sum,
            notion_client=self.client,
            now_fn=lambda: ref_t0 + timedelta(seconds=50),
        )
        t2 = read_turn(fpath)
        assert t2 is not None
        self.assertEqual(t2.notion.status, "synced")
        orig_block_id = t2.notion.turn_block_id
        self.assertIn("요약 실패", self.state.blocks[orig_block_id]["bulleted_list_item"]["rich_text"][0]["text"]["content"])

        # 2) Run sync --retry-failed with working summarizer -> PATCHes existing block!
        def ok_sum(t: TurnRecord, c: HubConfig, cur_title: str) -> SummaryResult:
            return SummaryResult(title="복구된 제목", turn="재시도로 요약 복구 완료", decisions=["복구 결정"], handoff="")

        res = sync_turns(
            self.paths,
            retry_failed=True,
            cfg=cfg,
            summarize_fn=ok_sum,
            notion_client=self.client,
        )
        self.assertEqual(res["synced"], 1)
        self.assertIn("재시도로 요약 복구 완료", self.state.blocks[orig_block_id]["bulleted_list_item"]["rich_text"][0]["text"]["content"])

    def test_sync_re_resolve_recovers_error_config(self) -> None:
        broken = self.root / "broken_repo"
        broken.mkdir()
        (broken / ".notion-logger.json").write_text("{bad", encoding="utf-8")

        t = TurnRecord(
            schema_version=1,
            turn_key="20261218T120000_codex_err1",
            dedup_key="codex:s2:0:1",
            agent="codex",
            profile="default",
            session_id="s2",
            turn_id="0",
            response_id="1",
            is_subagent=False,
            cwd=str(broken),
            project_root=str(broken),
            project="broken_repo",
            rex_block="",
            occurred_at="2026-12-18T12:00:00+09:00",
            occurred_date="2026-12-18",
            occurred_time="12:00",
            notion_target=NotionTarget(source="error", error="bad json"),
            raw=RawTurn(prompt="fix", response="ok"),
            summary=SummaryBlock(status="done", title="수정", turn="오류 수정"),
            notion=NotionSyncState(status="local_only"),
        )
        fpath = save_turn(self.paths, t)

        # Fix .notion-logger.json and run hub sync --re-resolve
        (broken / ".notion-logger.json").write_text(
            json.dumps({"database_id": self.db_id, "token_path": str(self.token_file)}),
            encoding="utf-8",
        )
        res = sync_turns(self.paths, re_resolve=True, notion_client=self.client)
        self.assertEqual(res["re_resolved"], 1)
        self.assertEqual(res["synced"], 1)
        updated = read_turn(fpath)
        assert updated is not None
        self.assertEqual(updated.notion.status, "synced")
        self.assertEqual(updated.notion_target.source, "repo")


if __name__ == "__main__":
    unittest.main()
