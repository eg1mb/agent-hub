"""Tests for summarizer isolation, mock Notion 2026-12-01 server, 3 toggles, dedup, 429, fallback PATCH, HOL, and positioned sync."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from agent_hub.models import HubConfig, NotionSyncState, NotionTarget, RawTurn, SummaryBlock, TurnRecord
from agent_hub.notion_client import NOTION_API_VERSION, NotionClient
from agent_hub.paths import HubPaths
from agent_hub.prompts import COMMON_SUMMARY_RULES
from agent_hub.store import read_turn, save_turn, update_session_entry
from agent_hub.summarizer import SUMMARY_DENY_RULES, SummarizerError, SummaryResult, summarize_turn
from agent_hub.worker import run_worker, sync_turns

KST = timezone(timedelta(hours=9))


class MockNotionState:
    """Thread-safe stateful mock Notion 2026-12-01 REST backend."""

    def __init__(self, data_source_id: str, parent_db_id: str = "99990000-1111-2222-3333-444455556666") -> None:
        self.data_source_id = data_source_id
        self.parent_db_id = parent_db_id
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str, dict[str, Any] | None, str]] = []
        self.pages: dict[str, dict[str, Any]] = {}
        self.children: dict[str, list[dict[str, Any]]] = {}
        self.blocks: dict[str, dict[str, Any]] = {}
        self.deleted_pages: set[str] = set()
        self.next_id = 1
        self.force_429_once: int = 0
        self.fail_patch_once_after_append: bool = False
        self.fail_append_for_text: dict[str, int] = {}
        self.trash_block_on_next_after_patch: str = ""
        self.has_agent_prop: bool = True
        self.max_page_size: int = 100

    def trash_block(self, block_id: str) -> None:
        with self.lock:
            if block_id in self.blocks:
                self.blocks[block_id]["in_trash"] = True

    def handle(
        self,
        method: str,
        path: str,
        body: bytes | None,
        notion_version: str = "",
    ) -> tuple[int, dict[str, str], bytes]:
        payload = json.loads(body.decode("utf-8")) if body else None
        parsed_url = urllib.parse.urlsplit(path)
        clean_path = parsed_url.path
        qs = urllib.parse.parse_qs(parsed_url.query)
        with self.lock:
            self.requests.append((method, clean_path, payload, notion_version))

            if notion_version and notion_version != NOTION_API_VERSION:
                return (
                    400,
                    {},
                    json.dumps({"code": "invalid_request", "message": f"unexpected Notion-Version {notion_version}"}).encode("utf-8"),
                )

            if self.force_429_once > 0:
                sec = self.force_429_once
                self.force_429_once = 0
                return 429, {"Retry-After": str(sec)}, json.dumps({"code": "rate_limited", "message": "rate limited"}).encode("utf-8")

            if method == "GET" and clean_path == f"/data_sources/{self.data_source_id}":
                props: dict[str, Any] = {
                    "작업": {"type": "title"},
                    "프로젝트": {"type": "select"},
                    "날짜": {"type": "date"},
                    "세션 ID": {"type": "rich_text"},
                    "상위 항목": {"type": "relation"},
                }
                if self.has_agent_prop:
                    props["에이전트"] = {"type": "select"}
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "object": "data_source",
                            "id": self.data_source_id,
                            "parent": {"type": "database_id", "database_id": self.parent_db_id},
                            "properties": props,
                        }
                    ).encode("utf-8"),
                )

            if method == "POST" and clean_path == "/pages":
                parent = (payload or {}).get("parent") or {}
                if parent.get("type") != "data_source_id" or parent.get("data_source_id") != self.data_source_id:
                    return (
                        400,
                        {},
                        json.dumps({"code": "validation_error", "message": "parent must specify data_source_id"}).encode("utf-8"),
                    )
                pid = f"page-{self.next_id}"
                self.next_id += 1
                self.pages[pid] = payload or {}
                self.children[pid] = []
                return 200, {}, json.dumps({"id": pid}).encode("utf-8")

            if method == "PATCH" and clean_path.startswith("/pages/"):
                pid = clean_path.rsplit("/", 1)[-1]
                if pid in self.deleted_pages:
                    return 404, {}, json.dumps({"code": "object_not_found", "message": "page deleted"}).encode("utf-8")
                if pid in self.pages and isinstance(payload, dict):
                    self.pages[pid]["properties"].update(payload.get("properties") or {})
                return 200, {}, json.dumps({"id": pid}).encode("utf-8")

            if method == "GET" and clean_path.startswith("/blocks/") and clean_path.endswith("/children"):
                blk_id = clean_path.split("/")[2]
                if blk_id in self.deleted_pages:
                    return 404, {}, json.dumps({"code": "object_not_found", "message": "parent page not found"}).encode("utf-8")
                all_items = self.children.get(blk_id, [])
                req_page_size = int(qs.get("page_size", ["100"])[0])
                eff_size = min(req_page_size, self.max_page_size)
                start_idx = int(qs.get("start_cursor", ["0"])[0]) if "start_cursor" in qs else 0
                slice_items = all_items[start_idx : start_idx + eff_size]
                next_idx = start_idx + len(slice_items)
                has_more = next_idx < len(all_items)
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "results": slice_items,
                            "has_more": has_more,
                            "next_cursor": str(next_idx) if has_more else None,
                        }
                    ).encode("utf-8"),
                )

            if method == "PATCH" and clean_path.startswith("/blocks/") and clean_path.endswith("/children"):
                blk_id = clean_path.split("/")[2]
                if blk_id in self.deleted_pages:
                    return 404, {}, json.dumps({"code": "object_not_found", "message": "parent page not found"}).encode("utf-8")
                if isinstance(payload, dict) and "after" in payload:
                    return (
                        400,
                        {},
                        json.dumps({"code": "validation_error", "message": "'after' is removed in 2026-03-11+; use 'position'"}).encode("utf-8"),
                    )

                raw_children = (payload or {}).get("children", [])
                for blk in raw_children:
                    if blk.get("type") == "bulleted_list_item":
                        txt = (((blk.get("bulleted_list_item") or {}).get("rich_text") or [{}])[0].get("text") or {}).get("content", "")
                        for needle, rem in list(self.fail_append_for_text.items()):
                            if rem > 0 and needle in txt:
                                self.fail_append_for_text[needle] = rem - 1
                                return 502, {}, json.dumps({"code": "internal_server_error", "message": f"forced failure for {needle}"}).encode("utf-8")

                position = (payload or {}).get("position")
                lst = self.children.setdefault(blk_id, [])
                insert_idx: int | None = None
                if isinstance(position, dict):
                    ptype = position.get("type")
                    if ptype == "start":
                        insert_idx = 0
                    elif ptype == "end":
                        insert_idx = len(lst)
                    elif ptype == "after_block":
                        anchor_id = str((position.get("after_block") or {}).get("id", ""))
                        if self.trash_block_on_next_after_patch and self.trash_block_on_next_after_patch == anchor_id:
                            if anchor_id in self.blocks:
                                self.blocks[anchor_id]["in_trash"] = True
                            self.trash_block_on_next_after_patch = ""
                        found_idx = None
                        for idx, existing in enumerate(lst):
                            if existing.get("id") == anchor_id and not existing.get("in_trash"):
                                found_idx = idx + 1
                                break
                        if found_idx is None:
                            return (
                                404,
                                {},
                                json.dumps({"code": "object_not_found", "message": f"after_block {anchor_id} not found"}).encode("utf-8"),
                            )
                        insert_idx = found_idx
                    else:
                        return 400, {}, json.dumps({"code": "validation_error", "message": f"invalid position type {ptype}"}).encode("utf-8")

                created: list[dict[str, Any]] = []
                for blk in raw_children:
                    bid = f"blk-{self.next_id}"
                    self.next_id += 1
                    stored = {"id": bid, "in_trash": False, **blk}
                    self.blocks[bid] = stored
                    created.append(stored)

                if insert_idx is None:
                    lst.extend(created)
                else:
                    lst[insert_idx:insert_idx] = created

                if self.fail_patch_once_after_append:
                    self.fail_patch_once_after_append = False
                    return 502, {}, json.dumps({"message": "simulated timeout after commit"}).encode("utf-8")
                return 200, {}, json.dumps({"results": created}).encode("utf-8")

            if method == "PATCH" and clean_path.startswith("/blocks/"):
                bid = clean_path.split("/")[2]
                if bid in self.blocks and isinstance(payload, dict):
                    self.blocks[bid].update(payload)
                return 200, {}, json.dumps({"id": bid}).encode("utf-8")

            return 404, {}, json.dumps({"code": "object_not_found", "message": f"not found: {method} {clean_path}"}).encode("utf-8")


def _make_client(state: MockNotionState) -> tuple[NotionClient, HTTPServer | None]:
    """Use a real loopback HTTPServer if allowed, else an identical in-process HTTP transport."""
    try:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else None
                ver = self.headers.get("Notion-Version", "")
                code, hdrs, resp_bytes = state.handle(method, self.path, raw, notion_version=ver)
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
            ver = headers.get("Notion-Version", "")
            code, hdrs, resp_bytes = state.handle(method, path, body, notion_version=ver)
            return code, {k.lower(): v for k, v in hdrs.items()}, resp_bytes

        return NotionClient(base_url="https://mock.local/v1", transport=transport), None


def _visible_bullet_texts(state: MockNotionState, day_page_id: str) -> list[str]:
    out: list[str] = []
    for blk in state.children.get(day_page_id, []):
        if blk.get("in_trash"):
            continue
        if blk.get("type") == "bulleted_list_item":
            rich = (blk.get("bulleted_list_item") or {}).get("rich_text") or []
            txt = "".join((seg.get("text") or {}).get("content", "") for seg in rich)
            out.append(txt)
        elif blk.get("type") == "heading_3":
            rich = (blk.get("heading_3") or {}).get("rich_text") or []
            txt = "".join((seg.get("text") or {}).get("content", "") for seg in rich)
            out.append(f"H3:{txt}")
    return out


class TestWorkerRetryAndNotion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = HubPaths.from_env(self.root / "hub")
        self.ds_id = "1234567890abcdef1234567890abcdef"
        self.legacy_db_id = "99990000111122223333444455556666"
        self.token_file = self.root / "mock_token.txt"
        self.token_file.write_text("mock_secret_token_value_12345\n", encoding="utf-8")
        self.work_dir = self.root / "my-proj"
        self.work_dir.mkdir()
        (self.work_dir / ".notion-logger.json").write_text(
            json.dumps({"data_source_id": self.ds_id, "token_path": str(self.token_file), "enabled": True}),
            encoding="utf-8",
        )
        self.state = MockNotionState(
            self.ds_id,
            parent_db_id="99990000-1111-2222-3333-444455556666",
        )
        self.client, self.srv = _make_client(self.state)

    def tearDown(self) -> None:
        if self.srv is not None:
            self.srv.shutdown()
            self.srv.server_close()
        self.tmp.cleanup()

    def _make_turn(
        self,
        suffix: str = "1",
        *,
        status: str = "pending",
        notion_status: str = "pending",
        occurred_at: str = "2026-12-18T10:15:00+09:00",
        session_id: str = "sess-1",
        summary_turn: str = "",
        summary_title: str = "",
    ) -> tuple[Path, TurnRecord]:
        date_part = occurred_at[:10]
        time_part = occurred_at[11:16]
        stamp = occurred_at[:19].replace("-", "").replace(":", "")
        t = TurnRecord(
            schema_version=1,
            turn_key=f"{stamp}_agy_key{suffix}",
            dedup_key=f"agy:{session_id}:0:{suffix}",
            agent="agy",
            profile="default",
            session_id=session_id,
            turn_id="0",
            response_id=suffix,
            is_subagent=False,
            agent_meta={
                "root_conversation_id": session_id,
                "fully_idle": True,
                "termination_reason": "NO_TOOL_CALL",
            },
            cwd=str(self.work_dir),
            project_root=str(self.work_dir),
            project="my-proj",
            occurred_at=occurred_at,
            occurred_date=date_part,
            occurred_time=time_part,
            notion_target=NotionTarget(
                source="repo",
                config_path=str(self.work_dir / ".notion-logger.json"),
                data_source_id=self.ds_id,
                token_path=str(self.token_file),
            ),
            raw=RawTurn(
                prompt="Please review token ntn_secret999999999999",
                response="Done updating",
                actions=["edit_file: /tmp/a.py"],
            ),
            summary=SummaryBlock(status=status, title=summary_title, turn=summary_turn),
            notion=NotionSyncState(status=notion_status),
        )
        return save_turn(self.paths, t), t

    def test_summarizer_isolation_settings_and_child_only_skip(self) -> None:
        _, turn = self._make_turn()
        cfg = HubConfig.default()
        cfg.summary["model"] = "gemini-4-hydrogen-medium"
        cfg.summary["effort"] = "low"
        captured: dict[str, Any] = {}

        def fake_runner(
            cmd: list[str],
            cwd: str,
            env: dict[str, str],
            timeout: int,
            stdin_text: str | None,
        ) -> subprocess.CompletedProcess[str]:
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            captured["timeout"] = timeout
            captured["stdin"] = stdin_text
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
        res = summarize_turn(turn, cfg, runner=fake_runner, executable="/usr/local/bin/agy")
        self.assertEqual(os.environ.get("AGENT_HUB_SKIP"), prev_skip)
        self.assertEqual(captured["child_skip"], "1")
        self.assertIsNone(captured["stdin"])
        self.assertEqual(captured["timeout"], 90)
        self.assertNotEqual(captured["cwd"], str(self.work_dir))
        self.assertTrue(captured["prompt_mask_ok"])
        self.assertIn(COMMON_SUMMARY_RULES, captured["cmd"][-1])
        self.assertIn("finish 도구", captured["cmd"][-1])
        self.assertIn("--model", captured["cmd"])
        self.assertIn("gemini-4-hydrogen-medium", captured["cmd"])
        self.assertIn("--effort", captured["cmd"])
        self.assertIn("low", captured["cmd"])
        self.assertIn("80s", captured["cmd"])
        self.assertEqual(captured["settings"]["permissions"]["deny"], SUMMARY_DENY_RULES)
        self.assertEqual(res.agent, "agy")
        self.assertEqual(res.model, "gemini-4-hydrogen-medium")
        self.assertEqual(res.effort, "low")
        self.assertEqual(res.agy_conversation_id, "sum-conv-123")
        self.assertEqual(res.title, "토큰 마스킹 개선")

    def test_summarizer_claude_and_codex_multi_agent_and_validation(self) -> None:
        _, turn = self._make_turn()

        # 1) Claude agent: stdin prompt, --safe-mode, --tools "", --no-session-persistence, --model, --effort
        cfg_claude = HubConfig.default()
        cfg_claude.summary.update({"agent": "claude", "model": "haiku", "effort": "medium", "timeout_sec": 45})
        cap_claude: dict[str, Any] = {}

        def fake_claude_runner(
            cmd: list[str],
            cwd: str,
            env: dict[str, str],
            timeout: int,
            stdin_text: str | None,
        ) -> subprocess.CompletedProcess[str]:
            cap_claude["cmd"] = cmd
            cap_claude["cwd"] = cwd
            cap_claude["timeout"] = timeout
            cap_claude["stdin"] = stdin_text
            cap_claude["child_skip"] = env.get("AGENT_HUB_SKIP")
            out = json.dumps({
                "is_error": False,
                "subtype": "success",
                "structured_output": {
                    "title": "클로드 요약",
                    "turn": "클로드로 요약을 생성함.",
                    "decisions": ["단일 규칙 유지"],
                    "handoff": "다음 단계 진행",
                },
            })
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        res_c = summarize_turn(turn, cfg_claude, runner=fake_claude_runner, executable="/usr/local/bin/claude")
        self.assertEqual(cap_claude["child_skip"], "1")
        self.assertEqual(cap_claude["timeout"], 45)
        self.assertNotEqual(cap_claude["cwd"], str(self.work_dir))
        self.assertIn("--safe-mode", cap_claude["cmd"])
        self.assertIn("--no-session-persistence", cap_claude["cmd"])
        self.assertIn("--tools", cap_claude["cmd"])
        self.assertIn("--model", cap_claude["cmd"])
        self.assertIn("haiku", cap_claude["cmd"])
        self.assertIn("--effort", cap_claude["cmd"])
        self.assertIn("medium", cap_claude["cmd"])
        self.assertIsNotNone(cap_claude["stdin"])
        self.assertIn(COMMON_SUMMARY_RULES, cap_claude["stdin"])
        self.assertNotIn("finish 도구", cap_claude["stdin"])
        self.assertNotIn("ntn_secret999999999999", cap_claude["stdin"])
        self.assertEqual(res_c.agent, "claude")
        self.assertEqual(res_c.model, "haiku")
        self.assertEqual(res_c.effort, "medium")
        self.assertEqual(res_c.agy_conversation_id, "")
        self.assertEqual(res_c.title, "클로드 요약")

        # Claude is_error=True raises SummarizerError
        def fake_claude_err(
            cmd: list[str], cwd: str, env: dict[str, str], timeout: int, stdin_text: str | None
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"is_error": True, "result": "quota exceeded"}), stderr="")

        with self.assertRaises(SummarizerError):
            summarize_turn(turn, cfg_claude, runner=fake_claude_err, executable="/usr/local/bin/claude")

        # 2) Codex agent: codex exec --ephemeral --output-schema -o <file> -c model_reasoning_effort="low"
        cfg_codex = HubConfig.default()
        cfg_codex.summary.update({"agent": "codex", "model": "", "effort": "low", "timeout_sec": 60})
        cap_codex: dict[str, Any] = {}

        def fake_codex_runner(
            cmd: list[str],
            cwd: str,
            env: dict[str, str],
            timeout: int,
            stdin_text: str | None,
        ) -> subprocess.CompletedProcess[str]:
            cap_codex["cmd"] = cmd
            cap_codex["cwd"] = cwd
            cap_codex["stdin"] = stdin_text
            cap_codex["child_skip"] = env.get("AGENT_HUB_SKIP")
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text(
                json.dumps(
                    {
                        "title": "코덱스 요약",
                        "turn": "코덱스 exec로 구조화 요약을 생성함.",
                        "decisions": [],
                        "handoff": "",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        res_x = summarize_turn(turn, cfg_codex, runner=fake_codex_runner, executable="/usr/local/bin/codex")
        self.assertEqual(cap_codex["child_skip"], "1")
        self.assertEqual(cap_codex["cmd"][1], "exec")
        self.assertIn("--ephemeral", cap_codex["cmd"])
        self.assertIn("--ignore-user-config", cap_codex["cmd"])
        self.assertIn("--sandbox", cap_codex["cmd"])
        self.assertIn("read-only", cap_codex["cmd"])
        self.assertNotIn("-m", cap_codex["cmd"])  # empty model omits -m
        self.assertIn('model_reasoning_effort="low"', cap_codex["cmd"])
        self.assertEqual(cap_codex["cmd"][-1], "-")
        self.assertIsNotNone(cap_codex["stdin"])
        self.assertIn(COMMON_SUMMARY_RULES, cap_codex["stdin"])
        self.assertNotIn("finish 도구", cap_codex["stdin"])
        self.assertEqual(res_x.agent, "codex")
        self.assertEqual(res_x.model, "")
        self.assertEqual(res_x.effort, "low")
        self.assertEqual(res_x.title, "코덱스 요약")

        # 3) Invalid agent and invalid effort raise SummarizerError
        cfg_bad_agent = HubConfig.default()
        cfg_bad_agent.summary["agent"] = "unknown"
        with self.assertRaises(SummarizerError):
            summarize_turn(turn, cfg_bad_agent, runner=fake_codex_runner, executable="/usr/local/bin/codex")

        cfg_bad_effort = HubConfig.default()
        cfg_bad_effort.summary["effort"] = "low; rm -rf /"
        with self.assertRaises(SummarizerError):
            summarize_turn(turn, cfg_bad_effort, runner=fake_codex_runner, executable="/usr/local/bin/agy")

    def test_single_request_toggles_transient_502_retry_and_dedup(self) -> None:
        fpath, _ = self._make_turn("a")
        cfg = HubConfig.default()  # write_agent_property is False by default
        sleeps: list[float] = []

        def fake_sum(t: TurnRecord, c: HubConfig, cur_title: str) -> SummaryResult:
            return SummaryResult(
                title="허브 구현",
                turn="단일 요청으로 토글 3종을 전송함.",
                decisions=["결정 1"],
                handoff="핸드오프 메모",
                agy_conversation_id="c-1",
            )

        # Simulate server committing block then dropping response (502):
        # 1-shot in-process transient retry should sleep once, find existing bullet, and NOT duplicate!
        self.state.fail_patch_once_after_append = True
        st1 = run_worker(
            self.paths,
            cfg=cfg,
            summarize_fn=fake_sum,
            notion_client=self.client,
            now_fn=lambda: datetime(2026, 12, 18, 10, 20, 0, tzinfo=KST),
            sleep_fn=sleeps.append,
        )
        self.assertEqual(st1["synced"], 1)
        self.assertEqual(sleeps, [1.0])
        t_done = read_turn(fpath)
        assert t_done is not None
        self.assertEqual(t_done.notion.status, "synced")
        self.assertTrue(t_done.notion.turn_block_id)

        # Verify all API calls sent Notion-Version: 2026-12-01
        self.assertTrue(all(ver == NOTION_API_VERSION for _, _, _, ver in self.state.requests if ver))

        # Verify no duplicate bullets under day_page_id and no redundant heading_3 on first turn
        day_children = self.state.children[t_done.notion.day_page_id]
        headings = [b for b in day_children if b["type"] == "heading_3"]
        self.assertEqual(len(headings), 0)
        bullets = [b for b in day_children if b["type"] == "bulleted_list_item"]
        self.assertEqual(len(bullets), 1)
        toggles = bullets[0]["bulleted_list_item"]["children"]
        self.assertEqual(len(toggles), 3)
        # Ensure parent row uses data_source_id, has NO date, child row has occurred_date and clean title
        parent_page = self.state.pages[t_done.notion.parent_page_id]
        day_page = self.state.pages[t_done.notion.day_page_id]
        self.assertEqual(parent_page["parent"], {"type": "data_source_id", "data_source_id": self.ds_id})
        self.assertEqual(day_page["parent"], {"type": "data_source_id", "data_source_id": self.ds_id})
        self.assertNotIn("날짜", parent_page["properties"])
        self.assertNotIn("에이전트", parent_page["properties"])
        self.assertEqual(day_page["properties"]["날짜"], {"date": {"start": "2026-12-18"}})
        self.assertEqual(day_page["properties"]["작업"]["title"][0]["text"]["content"], "허브 구현")

    def test_rate_limit_429_short_vs_long_and_fallback_recovery_patch(self) -> None:
        cfg = HubConfig.default()
        sleeps: list[float] = []

        # 1) Short 429 (<=15s): retried once in-process and succeeds immediately
        p_short, _ = self._make_turn("s429", status="done", summary_title="짧은429", summary_turn="짧은재시도")
        self.state.force_429_once = 2
        run_worker(self.paths, cfg=cfg, notion_client=self.client, sleep_fn=sleeps.append)
        t_short = read_turn(p_short)
        assert t_short is not None
        self.assertEqual(t_short.notion.status, "synced")
        self.assertEqual(sleeps, [2.0])

        # 2) Summary fails + long 429 (>15s): does NOT block sleeping 45s -> immediately marks failed
        sleeps.clear()
        fpath, _ = self._make_turn("b")

        def fail_sum(t: TurnRecord, c: HubConfig, cur_title: str) -> SummaryResult:
            raise RuntimeError("boom")

        self.state.force_429_once = 45
        ref_t0 = datetime(2026, 12, 18, 11, 0, 0, tzinfo=KST)
        run_worker(
            self.paths,
            cfg=cfg,
            summarize_fn=fail_sum,
            notion_client=self.client,
            now_fn=lambda: ref_t0,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(sleeps, [])
        t1 = read_turn(fpath)
        assert t1 is not None
        self.assertEqual(t1.summary.status, "failed")
        self.assertEqual(t1.notion.status, "failed")

        # 3) Plain `hub sync` with failing summarizer uploads fallback bullet first
        sync_turns(self.paths, cfg=cfg, summarize_fn=fail_sum, notion_client=self.client, sleep_fn=sleeps.append)
        t2 = read_turn(fpath)
        assert t2 is not None
        self.assertEqual(t2.summary.status, "failed")
        self.assertEqual(t2.notion.status, "synced")
        orig_block_id = t2.notion.turn_block_id
        self.assertIn("요약 실패", self.state.blocks[orig_block_id]["bulleted_list_item"]["rich_text"][0]["text"]["content"])

        # 4) Plain `hub sync` (no flags needed) with working summarizer -> PATCHes existing block!
        def ok_sum(t: TurnRecord, c: HubConfig, cur_title: str) -> SummaryResult:
            return SummaryResult(title="복구된 제목", turn="재시도로 요약 복구 완료", decisions=["복구 결정"], handoff="")

        res = sync_turns(
            self.paths,
            cfg=cfg,
            summarize_fn=ok_sum,
            notion_client=self.client,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(res["synced"], 1)
        self.assertIn("재시도로 요약 복구 완료", self.state.blocks[orig_block_id]["bulleted_list_item"]["rich_text"][0]["text"]["content"])

    def test_error_config_marks_failed_and_plain_sync_recovers_while_skipping_local_only(self) -> None:
        broken = self.root / "broken_repo"
        broken.mkdir()
        (broken / ".notion-logger.json").write_text("{bad", encoding="utf-8")

        disabled = self.root / "disabled_repo"
        disabled.mkdir()
        (disabled / ".notion-logger.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")

        t_err = TurnRecord(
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
            occurred_at="2026-12-18T12:00:00+09:00",
            occurred_date="2026-12-18",
            occurred_time="12:00",
            notion_target=NotionTarget(source="error", error="bad json"),
            raw=RawTurn(prompt="fix", response="ok"),
            summary=SummaryBlock(status="done", title="수정", turn="오류 수정"),
            notion=NotionSyncState(status="pending"),
        )
        t_local = TurnRecord(
            schema_version=1,
            turn_key="20261218T120100_codex_loc1",
            dedup_key="codex:s3:0:1",
            agent="codex",
            profile="default",
            session_id="s3",
            turn_id="0",
            response_id="1",
            is_subagent=False,
            cwd=str(disabled),
            project_root=str(disabled),
            project="disabled_repo",
            occurred_at="2026-12-18T12:01:00+09:00",
            occurred_date="2026-12-18",
            occurred_time="12:01",
            notion_target=NotionTarget(source="none"),
            raw=RawTurn(prompt="local", response="only"),
            summary=SummaryBlock(status="done", title="로컬", turn="로컬 전용"),
            notion=NotionSyncState(status="pending"),
        )
        f_err = save_turn(self.paths, t_err)
        f_loc = save_turn(self.paths, t_local)

        # Initial worker run: config error -> failed (NOT local_only); source=none -> local_only
        st_init = run_worker(self.paths, notion_client=self.client, sleep_fn=lambda _: None)
        self.assertEqual(st_init["failed"], 1)
        self.assertEqual(st_init["local_only"], 1)
        self.assertEqual(read_turn(f_err).notion.status, "failed")  # type: ignore[union-attr]
        self.assertEqual(read_turn(f_loc).notion.status, "local_only")  # type: ignore[union-attr]

        # Fix .notion-logger.json and run plain `hub sync` (no flags!):
        # recovers failed config turn automatically while leaving intentional local_only untouched!
        (broken / ".notion-logger.json").write_text(
            json.dumps({"data_source_id": self.ds_id, "token_path": str(self.token_file)}),
            encoding="utf-8",
        )
        dry = sync_turns(self.paths, dry_run=True, notion_client=self.client)
        self.assertEqual(dry["candidates"], 1)
        self.assertEqual(dry["turn_keys"], ["20261218T120000_codex_err1"])

        res = sync_turns(self.paths, notion_client=self.client, sleep_fn=lambda _: None)
        self.assertEqual(res["synced"], 1)
        updated_err = read_turn(f_err)
        updated_loc = read_turn(f_loc)
        assert updated_err is not None and updated_loc is not None
        self.assertEqual(updated_err.notion.status, "synced")
        self.assertEqual(updated_err.notion_target.source, "repo")
        self.assertEqual(updated_err.notion_target.data_source_id, self.ds_id)
        self.assertEqual(updated_loc.notion.status, "local_only")

    def test_positioned_insert_middle_start_and_leading_heading(self) -> None:
        cfg = HubConfig.default()

        # 1) 11:00 synced, 11:01 fails both attempts -> failed (does NOT block 11:02), 11:02 synced
        p0, _ = self._make_turn("m0", status="done", occurred_at="2026-12-18T11:00:00+09:00", summary_title="정렬", summary_turn="T1100")
        p1, _ = self._make_turn("m1", status="done", occurred_at="2026-12-18T11:01:00+09:00", summary_title="정렬", summary_turn="T1101")
        p2, _ = self._make_turn("m2", status="done", occurred_at="2026-12-18T11:02:00+09:00", summary_title="정렬", summary_turn="T1102")
        self.state.fail_append_for_text["T1101"] = 2

        run_worker(self.paths, cfg=cfg, notion_client=self.client, sleep_fn=lambda _: None)
        t0, t1, t2 = read_turn(p0), read_turn(p1), read_turn(p2)
        assert t0 and t1 and t2
        self.assertEqual(t0.notion.status, "synced")
        self.assertEqual(t1.notion.status, "failed")
        self.assertEqual(t2.notion.status, "synced")
        day_id = t0.notion.day_page_id
        self.assertEqual(_visible_bullet_texts(self.state, day_id), ["[11:00] T1100", "[11:02] T1102"])

        # 2) Recover failed 11:01 via plain `hub sync` -> inserted via position.after_block(11:00)!
        sync_turns(self.paths, cfg=cfg, notion_client=self.client, sleep_fn=lambda _: None)
        self.assertEqual(
            _visible_bullet_texts(self.state, day_id),
            ["[11:00] T1100", "[11:01] T1101", "[11:02] T1102"],
        )

        # 3) Late-arriving 10:59 turn -> inserted at very start via position.start!
        self._make_turn("m_start", status="done", occurred_at="2026-12-18T10:59:00+09:00", summary_title="정렬", summary_turn="T1059")
        run_worker(self.paths, cfg=cfg, notion_client=self.client, sleep_fn=lambda _: None)
        self.assertEqual(
            _visible_bullet_texts(self.state, day_id),
            ["[10:59] T1059", "[11:00] T1100", "[11:01] T1101", "[11:02] T1102"],
        )

        # 4) If a leading heading_3 sits at top, an even earlier 10:58 turn inserts AFTER the heading, not above it!
        heading_blk = {
            "id": "blk-heading-top",
            "in_trash": False,
            "type": "heading_3",
            "heading_3": {"rich_text": [{"type": "text", "text": {"content": "📅 2026-12-18"}}]},
        }
        self.state.blocks["blk-heading-top"] = heading_blk
        self.state.children[day_id].insert(0, heading_blk)

        self._make_turn("m_after_h", status="done", occurred_at="2026-12-18T10:58:00+09:00", summary_title="정렬", summary_turn="T1058")
        run_worker(self.paths, cfg=cfg, notion_client=self.client, sleep_fn=lambda _: None)
        self.assertEqual(
            _visible_bullet_texts(self.state, day_id),
            ["H3:📅 2026-12-18", "[10:58] T1058", "[10:59] T1059", "[11:00] T1100", "[11:01] T1101", "[11:02] T1102"],
        )

    def test_deleted_anchor_fallback_inflight_race_and_parent_404(self) -> None:
        cfg = HubConfig.default()
        p_a, _ = self._make_turn("dA", status="done", occurred_at="2026-12-18T10:59:00+09:00", summary_title="폴백", summary_turn="A1059")
        p_b, _ = self._make_turn("dB", status="done", occurred_at="2026-12-18T11:00:00+09:00", summary_title="폴백", summary_turn="B1100")
        p_d, _ = self._make_turn("dD", status="done", occurred_at="2026-12-18T11:02:00+09:00", summary_title="폴백", summary_turn="D1102")
        run_worker(self.paths, cfg=cfg, notion_client=self.client, sleep_fn=lambda _: None)
        t_a, t_b, t_d = read_turn(p_a), read_turn(p_b), read_turn(p_d)
        assert t_a and t_b and t_d
        day_id = t_a.notion.day_page_id

        # Simulate in-flight deletion of anchor B right as PATCH attempts after_block(B):
        # Worker must catch 404, re-fetch remote children, recompute anchor -> A, and succeed!
        self.state.trash_block_on_next_after_patch = t_b.notion.turn_block_id
        p_c, _ = self._make_turn("dC", status="done", occurred_at="2026-12-18T11:01:00+09:00", summary_title="폴백", summary_turn="C1101")
        run_worker(self.paths, cfg=cfg, notion_client=self.client, sleep_fn=lambda _: None)
        t_c = read_turn(p_c)
        assert t_c
        self.assertEqual(t_c.notion.status, "synced")
        self.assertEqual(
            _visible_bullet_texts(self.state, day_id),
            ["[10:59] A1059", "[11:01] C1101", "[11:02] D1102"],
        )

        # If the parent day_page itself is deleted (404), worker must NOT blindly append or falsely succeed
        self.state.deleted_pages.add(day_id)
        p_e, _ = self._make_turn("dE", status="done", occurred_at="2026-12-18T11:01:30+09:00", summary_title="폴백", summary_turn="E1101")
        run_worker(self.paths, cfg=cfg, notion_client=self.client, sleep_fn=lambda _: None)
        t_e = read_turn(p_e)
        assert t_e
        self.assertEqual(t_e.notion.status, "failed")

    def test_paginated_children_and_legacy_session_map_continuity(self) -> None:
        cfg = HubConfig.default()
        self.state.max_page_size = 2  # Force multi-page cursor pagination

        # Seed legacy session_map keyed by old database_id + pre-existing pages on mock server
        self.state.pages["legacy-parent"] = {"properties": {"작업": {"title": [{"text": {"content": "기존세션"}}]}}}
        self.state.pages["legacy-day"] = {"properties": {"작업": {"title": [{"text": {"content": "기존세션"}}]}}}
        self.state.children["legacy-day"] = []
        update_session_entry(
            self.paths,
            f"{self.legacy_db_id}:agy:sess-legacy",
            {
                "parent_id": "legacy-parent",
                "title": "기존세션",
                "days": {"2026-12-18": "legacy-day"},
                "last_heading_date": "2026-12-18",
                "updated_at": "2026-12-18T10:00:00+09:00",
            },
        )

        # Sync 4 turns (10:00, 10:02, 10:03, 10:04) -> all reuse legacy-day page (no new parent created!)
        for idx, tm in enumerate(["10:00:00", "10:02:00", "10:03:00", "10:04:00"]):
            self._make_turn(
                f"leg{idx}",
                status="done",
                session_id="sess-legacy",
                occurred_at=f"2026-12-18T{tm}+09:00",
                summary_title="기존세션",
                summary_turn=f"L{idx}",
            )
        run_worker(self.paths, cfg=cfg, notion_client=self.client)
        self.assertEqual(len(self.state.pages), 2)  # Still only legacy-parent & legacy-day!

        # Now recover delayed 10:01 turn across paginated children (page_size=2 -> 3 pages)
        self._make_turn(
            "leg_mid",
            status="done",
            session_id="sess-legacy",
            occurred_at="2026-12-18T10:01:00+09:00",
            summary_title="기존세션",
            summary_turn="LMID",
        )
        run_worker(self.paths, cfg=cfg, notion_client=self.client)
        self.assertEqual(
            _visible_bullet_texts(self.state, "legacy-day"),
            ["[10:00] L0", "[10:01] LMID", "[10:02] L1", "[10:03] L2", "[10:04] L3"],
        )


if __name__ == "__main__":
    unittest.main()
