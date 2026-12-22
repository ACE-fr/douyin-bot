#!/opt/seestars/venv/bin/python
"""Offline unit tests for douyin_chat.py and douyin-ctl.py chat resilience & CLI wiring."""
from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BIN_DIR = Path(__file__).resolve().parent.parent / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import douyin_cdp as cdpmod  # noqa: E402
import douyin_chat as dchat  # noqa: E402


def _load_douyin_ctl_module():
    """Import bin/douyin-ctl.py cleanly for offline parser & handler testing."""
    ctl_path = BIN_DIR / "douyin-ctl.py"
    spec = importlib.util.spec_from_file_location("douyin_ctl_mod", str(ctl_path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # If websocket-client isn't installed in system Python, provide a lightweight stub
    # only if needed by sibling modules that have not yet guarded `import websocket`.
    injected_ws = False
    if "websocket" not in sys.modules:
        try:
            import websocket  # noqa: F401
        except ImportError:
            stub = type(sys)("websocket")
            stub.WebSocketTimeoutException = TimeoutError  # type: ignore[attr-defined]
            sys.modules["websocket"] = stub
            injected_ws = True
    try:
        spec.loader.exec_module(mod)
    finally:
        if injected_ws:
            sys.modules.pop("websocket", None)
    return mod


def _init_temp_state_db(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS patrol_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS allowed_chats (
                chat_name TEXT PRIMARY KEY,
                note TEXT
            );
            CREATE TABLE IF NOT EXISTS send_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_name TEXT,
                sent_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT,
                action TEXT,
                detail TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        con.commit()
    finally:
        con.close()


class TestDouyinChatPure(unittest.TestCase):
    def test_build_share_work_info_note_and_video(self):
        note = dchat.build_share_work_info({
            "itemId": "7000000000000000002",
            "awemeType": 68,
            "content_name": "示例博主A",
            "content_title": "示例图文合集",
            "image_count": 2,
        })
        self.assertEqual(note["aweme_id"], "7000000000000000002")
        self.assertEqual(note["type"], "note")
        self.assertEqual(note["url"], "https://www.douyin.com/note/7000000000000000002")
        self.assertEqual(note["image_count"], 2)

        vid = dchat.build_share_work_info({
            "itemId": "7000000000000000001",
            "awemeType": 0,
            "content_name": "示例博主B",
            "content_title": "测试视频",
        })
        self.assertEqual(vid["type"], "video")
        self.assertEqual(vid["url"], "https://www.douyin.com/video/7000000000000000001")

        self.assertIsNone(dchat.build_share_work_info({"text": "plain text"}))

    def test_extract_urls_from_text(self):
        urls = dchat.extract_urls_from_text("快看 https://www.douyin.com/video/7000000000000000001 还有 https://v.douyin.com/abc123/")
        self.assertEqual(len(urls), 2)
        self.assertEqual(urls[0]["aweme_id"], "7000000000000000001")
        self.assertEqual(urls[1]["type"], "short_url")

    def test_select_mention_candidate_priority(self):
        items = [
            {"idx": 0, "name": "示例群主", "role": "群主"},
            {"idx": 1, "name": "示例成员B", "role": ""},
            {"idx": 2, "name": "神123", "role": ""},
        ]
        self.assertEqual(dchat.select_mention_candidate(items, "示例群主")["idx"], 0)
        self.assertEqual(dchat.select_mention_candidate(items, "@示例群主")["idx"], 0)
        self.assertEqual(dchat.select_mention_candidate(items, "成员B")["idx"], 1)
        self.assertEqual(dchat.select_mention_candidate(items, "神123")["idx"], 2)
        self.assertIsNone(dchat.select_mention_candidate(items, "不存在的人"))

    def test_select_quote_message_candidate_including_last_me(self):
        msgs = [
            {"box_idx": 3, "msg_id": "7000000000000000101", "sender": "示例账号", "is_from_me": True, "text": "早安"},
            {"box_idx": 2, "msg_id": "7000000000000000102", "sender": "示例群主", "is_from_me": False, "text": "", "share": {"aweme_id": "7000000000000000002", "author": "示例博主A", "title": "示例主题"}},
            {"box_idx": 1, "msg_id": "7000000000000000103", "sender": "示例账号", "is_from_me": True, "text": "这段内容太有意思了"},
            {"box_idx": 0, "msg_id": "7000000000000000104", "sender": "示例群主", "is_from_me": False, "text": "哈哈确实"},
        ]
        # Exact msg_id
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "7000000000000000102")["box_idx"], 2)
        # last, last_other, last_me / latest_me
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "last")["box_idx"], 0)
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "last_other")["box_idx"], 0)
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "last_me")["box_idx"], 1)
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "latest_me")["box_idx"], 1)
        # text snippet & sender:snippet
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "太有意思")["box_idx"], 1)
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "示例群主:示例博主A")["box_idx"], 2)
        self.assertIsNone(dchat.select_quote_message_candidate(msgs, "完全没有的词"))
        # last_me when none from me
        self.assertIsNone(dchat.select_quote_message_candidate([msgs[1], msgs[3]], "last_me"))

    def test_validate_local_image(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # Valid PNG
            png = td_path / "sample.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
            res = dchat.validate_local_image(str(png))
            self.assertTrue(res["ok"])
            self.assertEqual(res["ext"], ".png")
            self.assertEqual(res["size_bytes"], 72)

            # Valid uppercase extension
            jpg = td_path / "photo.JPG"
            jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"1" * 16)
            self.assertTrue(dchat.validate_local_image(str(jpg))["ok"])

            # Empty path / missing / directory
            self.assertFalse(dchat.validate_local_image("")["ok"])
            self.assertIn("image_not_found", dchat.validate_local_image(str(td_path / "missing.png"))["error"])
            self.assertIn("image_not_a_file", dchat.validate_local_image(str(td_path))["error"])

            # Unsupported extension
            txt = td_path / "note.txt"
            txt.write_text("hello", encoding="utf-8")
            bad_ext = dchat.validate_local_image(str(txt))
            self.assertFalse(bad_ext["ok"])
            self.assertIn("unsupported_image_extension", bad_ext["error"])

            # Empty file
            empty = td_path / "empty.webp"
            empty.write_bytes(b"")
            self.assertEqual(dchat.validate_local_image(str(empty))["error"], "image_file_empty")

            # Exceeds max_bytes
            big = td_path / "big.jpg"
            big.write_bytes(b"x" * 200)
            too_big = dchat.validate_local_image(str(big), max_bytes=100)
            self.assertFalse(too_big["ok"])
            self.assertIn("image_too_large", too_big["error"])

    def test_scroll_up_helpers(self):
        self.assertEqual(dchat.clamp_scroll_up_steps(0), 0)
        self.assertEqual(dchat.clamp_scroll_up_steps(-5), 0)
        self.assertEqual(dchat.clamp_scroll_up_steps(3), 3)
        self.assertEqual(dchat.clamp_scroll_up_steps(99), 10)
        self.assertEqual(dchat.clamp_scroll_up_steps(None), 0)

        # column-reverse: scrollTop goes negative as user scrolls UP
        p1 = dchat.evaluate_scroll_up_progress(
            boxes_before=15,
            boxes_after=30,
            top_before=0,
            top_after=-480,
            scroll_height_after=2400,
            client_height_after=600,
            is_column_reverse=True,
        )
        self.assertTrue(p1["loaded_more"])
        self.assertEqual(p1["new_boxes"], 15)
        self.assertTrue(p1["moved"])
        self.assertFalse(p1["at_top_edge"])

        # column-reverse at oldest top edge: scrollTop == -(scrollHeight - clientHeight)
        p2 = dchat.evaluate_scroll_up_progress(
            boxes_before=30,
            boxes_after=30,
            top_before=-1800,
            top_after=-1800,
            scroll_height_after=2400,
            client_height_after=600,
            is_column_reverse=True,
        )
        self.assertFalse(p2["loaded_more"])
        self.assertFalse(p2["moved"])
        self.assertTrue(p2["at_top_edge"])

        # Standard column at top edge: scrollTop == 0
        p3 = dchat.evaluate_scroll_up_progress(
            boxes_before=20,
            boxes_after=20,
            top_before=2,
            top_after=0,
            scroll_height_after=1500,
            client_height_after=500,
            is_column_reverse=False,
        )
        self.assertTrue(p3["at_top_edge"])

    def test_select_emoji_reaction_candidate(self):
        items = [
            {"idx": 0, "label": "[微笑]", "title": "[微笑]", "x": 80, "y": 100},
            {"idx": 1, "label": "[酷拽]", "title": "[酷拽]", "x": 110, "y": 100},
            {"idx": 2, "label": "[赞]", "alt": "赞", "x": 140, "y": 100},
            {"idx": 3, "label": "[爱心]", "alt": "爱心", "x": 170, "y": 100},
            {"idx": 4, "label": "[笑哭]", "alt": "笑哭", "x": 200, "y": 100},
        ]
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "微笑")["idx"], 0)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "smile")["idx"], 0)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "😎")["idx"], 1)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "赞")["idx"], 2)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "like")["idx"], 2)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "👍")["idx"], 2)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "heart")["idx"], 3)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "❤️")["idx"], 3)
        self.assertEqual(dchat.select_emoji_reaction_candidate(items, "😂")["idx"], 4)
        self.assertIsNone(dchat.select_emoji_reaction_candidate(items, "不存在的表情"))

    def test_normalize_dm_profile_url(self):
        self.assertEqual(
            dchat.normalize_dm_profile_url("MS4wLjABAAAA_test_uid"),
            "https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
        )
        self.assertEqual(
            dchat.normalize_dm_profile_url("/user/MS4wLjABAAAA_test_uid"),
            "https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
        )
        self.assertEqual(
            dchat.normalize_dm_profile_url("https://www.douyin.com/user/MS4wLjABAAAA_test_uid"),
            "https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
        )
        with self.assertRaises(ValueError):
            dchat.normalize_dm_profile_url("https://www.douyin.com/chat")
        with self.assertRaises(ValueError):
            dchat.normalize_dm_profile_url("self")
        with self.assertRaises(ValueError):
            dchat.normalize_dm_profile_url("https://example.com/user/abc")

    def test_format_chat_timestamp_variants(self):
        # 10-digit epoch sec & 13-digit epoch ms (int and string, matching ext['s:server_message_create_time'])
        ts_sec = dchat.format_chat_timestamp(1766304000)
        ts_ms = dchat.format_chat_timestamp(1766304000123)
        ts_str_ms = dchat.format_chat_timestamp("1766304000123")
        self.assertRegex(ts_sec, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(ts_sec, ts_ms)
        self.assertEqual(ts_sec, ts_str_ms)
        # ISO string
        ts_iso = dchat.format_chat_timestamp("2026-12-21T10:15:30.000Z")
        self.assertRegex(ts_iso, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        # Plain local string
        self.assertEqual(dchat.format_chat_timestamp("2026-12-21 18:15:30"), "2026-12-21 18:15:30")
        # Missing / invalid / boolean
        self.assertEqual(dchat.format_chat_timestamp(None), "")
        self.assertEqual(dchat.format_chat_timestamp(""), "")
        self.assertEqual(dchat.format_chat_timestamp(0), "")
        self.assertEqual(dchat.format_chat_timestamp(True), "")

    def test_resolve_chat_messages_group_sender_and_timestamps_bug8(self):
        # Newest-first raw_items (mimicking column-reverse boxes[0..4]):
        # - box 0: consecutive message from member A (sender_dom="", sender_id="100001"), time_dom=""
        # - box 1: unmapped group member B (sender_dom="", sender_id="100002") -> must NOT become group name!
        # - box 2: unmapped group member with no sender_id -> must become "unknown", NEVER group name!
        # - box 3: own message (is_from_me=True, sender_dom="") -> "我"
        # - box 4 (OUTSIDE limit=4!): first bubble of member A burst carrying sender_dom="示例成员A"
        raw_group = [
            {"box_idx": 0, "msg_id": "7000000000000000505", "sender_dom": "", "sender_id": "100001", "is_from_me": False, "created_at": "1766304120000", "time_dom": "", "kind": "text", "text": "连续第二句"},
            {"box_idx": 1, "msg_id": "7000000000000000504", "sender_dom": "", "sender_id": "100002", "is_from_me": False, "created_at": 1766304060000, "time_dom": "", "kind": "text", "text": "未出现在前排的成员"},
            {"box_idx": 2, "msg_id": "7000000000000000503", "sender_dom": "", "sender_id": "", "is_from_me": False, "created_at": None, "time_dom": "18:00", "kind": "text", "text": "匿名特殊气泡"},
            {"box_idx": 3, "msg_id": "7000000000000000502", "sender_dom": "", "sender_id": "999999", "is_from_me": True, "created_at": 1766304010000, "time_dom": "", "kind": "text", "text": "我发的回复"},
            {"box_idx": 4, "msg_id": "7000000000000000501", "sender_dom": "示例成员A", "sender_id": "100001", "is_from_me": False, "created_at": 1766304000000, "time_dom": "17:58", "kind": "text", "text": "第一句"},
        ]
        res = dchat.resolve_chat_messages(raw_group, chat_name="示例群聊", is_group=True, limit=4)
        self.assertTrue(res["is_group"])
        msgs = res["messages"]
        self.assertEqual(len(msgs), 4)
        # Chronological oldest -> newest: box 3, 2, 1, 0
        self.assertEqual(msgs[0]["sender"], "我")
        self.assertRegex(msgs[0]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(msgs[1]["sender"], "unknown")
        self.assertEqual(msgs[1]["time"], "18:00")
        self.assertEqual(msgs[2]["sender"], "user:100002")
        self.assertRegex(msgs[2]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        # Consecutive bubble mapped from box 4 outside limit!
        self.assertEqual(msgs[3]["sender"], "示例成员A")
        self.assertEqual(msgs[3]["sender_id"], "100001")
        self.assertRegex(msgs[3]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        # CRITICAL: group name MUST NEVER appear as sender in a group chat
        for m in msgs:
            self.assertNotEqual(m["sender"], "示例群聊")

        # 1-on-1 DM: peer message without sender_dom still resolves cleanly to chat_name
        raw_dm = [
            {"box_idx": 0, "msg_id": "7000000000000000601", "sender_dom": "", "sender_id": "200001", "is_from_me": False, "created_at": 1766304000000, "time_dom": "", "kind": "text", "text": "私聊消息"},
        ]
        res_dm = dchat.resolve_chat_messages(raw_dm, chat_name="示例好友", is_group=False, limit=5)
        self.assertFalse(res_dm["is_group"])
        self.assertEqual(res_dm["messages"][0]["sender"], "示例好友")
        self.assertRegex(res_dm["messages"][0]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_normalize_inbox_conversation_separates_heat_days_and_real_unread_item1(self):
        # Group row with 🔥 streak 146 and zero real unread -> unread MUST be "" (never "146")!
        c1 = dchat.normalize_inbox_conversation({
            "name": "示例群聊",
            "unread": "",
            "muted_unread": False,
            "heat_days": 146,
            "is_group": True,
            "time": "18:30",
            "preview": "示例消息预览",
        })
        self.assertEqual(c1["name"], "示例群聊")
        self.assertEqual(c1["unread"], "")
        self.assertFalse(c1["muted_unread"])
        self.assertEqual(c1["heat_days"], 146)
        self.assertTrue(c1["is_group"])

        # Row with BOTH real numeric unread badge AND 🔥 streak
        c2 = dchat.normalize_inbox_conversation({
            "name": "示例好友A",
            "unread": "5",
            "muted_unread": False,
            "heat_days": "30",
            "time": "18:35",
            "preview": "新消息",
        })
        self.assertEqual(c2["unread"], "5")
        self.assertEqual(c2["heat_days"], 30)

        # Row with muted unread dot (no numeric badge)
        c3 = dchat.normalize_inbox_conversation({
            "name": "示例免打扰群",
            "unread": "0",
            "muted_unread": True,
            "heat_days": None,
            "time": "昨天",
            "preview": "免打扰消息",
        })
        self.assertEqual(c3["unread"], "")
        self.assertTrue(c3["muted_unread"])
        self.assertNotIn("heat_days", c3)


class _FakeCDP:
    """Minimal mocked CDP client recording calls for offline behavior verification."""

    def __init__(self, eval_side_effects=None, call_responses=None):
        self.eval_side_effects = list(eval_side_effects or [])
        self.call_responses = dict(call_responses or {})
        self.calls = []
        self.events = []
        self.target_id = "FAKE_CHAT_TID"
        self.role = "chat"
        self.tab_url = "https://www.douyin.com/chat"

    def eval_js(self, expr, **kwargs):
        if self.eval_side_effects:
            nxt = self.eval_side_effects.pop(0)
            return nxt(expr) if callable(nxt) else nxt
        return None

    def call(self, method, params=None, **kwargs):
        self.calls.append((method, params or {}))
        resp = self.call_responses.get(method)
        if callable(resp):
            return resp(params or {})
        return resp if resp is not None else {}

    def bring_to_front(self):
        self.calls.append(("Page.bringToFront", {}))

    def pump_events(self, duration=0.1):
        pass

    def close(self):
        pass


class TestDouyinChatMockedFlows(unittest.TestCase):
    def test_send_chat_image_dry_run_never_calls_set_file_input_files(self):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "demo.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"A" * 32)
            cdp = _FakeCDP(
                eval_side_effects=[
                    {"found": True, "selector": 'input[type="file"][accept*="image"]', "accept": "image/*", "multiple": False, "disabled": False},
                ]
            )
            res = dchat.send_chat_image(cdp, str(img), dry_run=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            self.assertFalse(res["sent"])
            self.assertFalse(res["image_staged"])
            called_methods = [m for m, _ in cdp.calls]
            self.assertNotIn("DOM.setFileInputFiles", called_methods)

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_send_chat_image_live_uses_dom_set_file_input_files(self, _sleep):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "demo.jpg"
            img.write_bytes(b"\xff\xd8\xff\xe0" + b"B" * 32)
            cdp = _FakeCDP(
                eval_side_effects=[
                    {"found": True, "selector": '.MsgInputFileUploadim-saas-fileUploader input.semi-upload-hidden-input[type="file"]', "accept": "", "disabled": False},
                    {"ok": True, "boxes": 10, "scroll_top": 0, "scroll_height": 800, "client_height": 500, "is_column_reverse": True, "px": 600, "py": 300, "title": "示例好友"},
                    {"ok": True, "boxes": 11, "scroll_top": 0, "scroll_height": 960, "client_height": 500, "is_column_reverse": True, "px": 600, "py": 300, "title": "示例好友"},
                ],
                call_responses={
                    "DOM.getDocument": {"root": {"nodeId": 1}},
                    "DOM.querySelector": {"nodeId": 42},
                    "DOM.setFileInputFiles": {},
                },
            )
            # Simulate an upload XHR event arriving during pump_events to verify incremental drain
            def _pump_with_xhr(duration=0.1):
                cdp.events.append({
                    "method": "Network.responseReceived",
                    "params": {"response": {"status": 200, "url": "https://www.douyin.com/im/send_message?foo=1"}},
                })
            cdp.pump_events = _pump_with_xhr

            res = dchat.send_chat_image(cdp, str(img), dry_run=False, verify_timeout=2.0)
            self.assertTrue(res["ok"])
            self.assertTrue(res["sent"])
            self.assertTrue(res["verified"])
            self.assertTrue(res["dom_grew"])
            # Regression: DOM.getDocument MUST use depth=0 (not depth=-1)
            doc_calls = [p for m, p in cdp.calls if m == "DOM.getDocument"]
            self.assertEqual(doc_calls, [{"depth": 0}])
            # Regression: Network.enable MUST pass cdpmod.NETWORK_ENABLE_PARAMS
            net_calls = [p for m, p in cdp.calls if m == "Network.enable"]
            self.assertEqual(net_calls, [cdpmod.NETWORK_ENABLE_PARAMS])
            # Regression: cdp.events MUST be drained incrementally (empty after loop) and XHR captured
            self.assertEqual(cdp.events, [])
            self.assertEqual(len(res["send_xhrs"]), 1)
            self.assertEqual(res["send_xhrs"][0]["status"], 200)
            set_calls = [(m, p) for m, p in cdp.calls if m == "DOM.setFileInputFiles"]
            self.assertEqual(len(set_calls), 1)
            self.assertEqual(set_calls[0][1]["nodeId"], 42)
            self.assertEqual(set_calls[0][1]["files"], [str(img.resolve())])

    def test_send_chat_image_clicks_counted_preview_send_button(self):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "demo2.jpg"
            img.write_bytes(b"\xff\xd8\xff\xe0" + b"C" * 32)
            modal_js_seen = []
            clicked_send = [False]

            def _eval_side(expr):
                if "querySelector(sel)" in expr:
                    return {"found": True, "selector": 'input[type="file"]', "accept": "", "disabled": False}
                if "messageMessageBoxmessageBox" in expr:
                    # Simulate virtualized list cap (boxes stays 12!) where newest msg_id advances after send
                    return {
                        "ok": True,
                        "boxes": 12,
                        "latest_msg_id": "7000000000000000999" if clicked_send[0] else "7000000000000000888",
                        "scroll_top": 0,
                        "scroll_height": 800,
                        "client_height": 500,
                        "is_column_reverse": True,
                        "px": 600,
                        "py": 300,
                        "title": "示例好友",
                    }
                if "sendRe" in expr:
                    modal_js_seen.append(expr)
                    return {"x": 650.0, "y": 460.0, "label": "发送 (1)"}
                return None

            cdp = _FakeCDP(
                eval_side_effects=[_eval_side] * 10,
                call_responses={
                    "DOM.getDocument": {"root": {"nodeId": 1}},
                    "DOM.querySelector": {"nodeId": 55},
                    "DOM.setFileInputFiles": {},
                },
            )

            def _human_click(x, y):
                if x == 650.0 and y == 460.0:
                    clicked_send[0] = True
                    cdp.events.append({
                        "method": "Network.responseReceived",
                        "params": {"response": {"status": 200, "url": "https://imapi.douyin.com/v1/message/send"}},
                    })
            cdp.human_click = _human_click

            fake_t = [0.0]

            def _adv_time():
                fake_t[0] += 0.5
                return fake_t[0]

            with mock.patch("douyin_chat.time.sleep", return_value=None), \
                 mock.patch("douyin_chat.time.time", side_effect=_adv_time):
                res = dchat.send_chat_image(cdp, str(img), dry_run=False, verify_timeout=3.0)

            self.assertTrue(res["ok"] and res["verified"] and res["preview_send_clicked"] and res["dom_updated"])
            self.assertEqual(res["latest_msg_id_after"], "7000000000000000999")
            self.assertTrue(modal_js_seen and "发送" in modal_js_seen[0] and "\\d+" in modal_js_seen[0])

    def test_collect_chat_messages_js_never_uses_is_my_message_bug8(self):
        captured_js = []
        cdp = _FakeCDP(
            eval_side_effects=[
                lambda expr: (captured_js.append(expr) or {
                    "ok": True,
                    "title": "示例群聊",
                    "is_group": True,
                    "member_map": {"100001": "示例成员A"},
                    "total_dom_boxes": 1,
                    "items": [
                        {
                            "box_idx": 0,
                            "msg_id": "7000000000000000701",
                            "sender_dom": "",
                            "sender_id": "100001",
                            "is_from_me": False,
                            "created_at": "1766304120000",
                            "time_dom": "",
                            "kind": "text",
                            "text": "测试",
                        }
                    ],
                })
            ]
        )
        res = dchat.collect_chat_messages(cdp, "示例群聊", limit=5)
        self.assertTrue(res["ok"])
        self.assertEqual(len(captured_js), 1)
        # Bug 8 regression: must NEVER read m.isMyMessage (true even on other members' messages on live Douyin Web!)
        self.assertNotIn("isMyMessage", captured_js[0])
        self.assertIn("isFromMe", captured_js[0])
        self.assertIn("s:server_message_create_time", captured_js[0])
        self.assertEqual(res["messages"][0]["sender"], "示例成员A")
        self.assertRegex(res["messages"][0]["time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_scroll_chat_history_up_loads_more_chronologically(self, _sleep):
        metrics_seq = [
            {"ok": True, "boxes": 10, "scroll_top": 0, "scroll_height": 1000, "client_height": 500, "is_column_reverse": True, "px": 640, "py": 300, "title": "示例群聊"},
            {"ok": True, "boxes": 20, "scroll_top": -420, "scroll_height": 2000, "client_height": 500, "is_column_reverse": True, "px": 640, "py": 300, "title": "示例群聊"},
            {"ok": True, "boxes": 20, "scroll_top": -420, "scroll_height": 2000, "client_height": 500, "is_column_reverse": True, "px": 640, "py": 300, "title": "示例群聊"},
        ]
        # collect_chat_messages expects newest first (boxes[0] newest) -> reverses to chronological
        collect_raw = {
            "ok": True,
            "title": "示例群聊",
            "is_group": True,
            "total_dom_boxes": 20,
            "items": [
                {"box_idx": 0, "msg_id": "7000000000000000202", "sender": "成员A", "is_from_me": False, "time": "10:02", "kind": "text", "text": "最新消息", "quoted": None, "parsed_content": None},
                {"box_idx": 1, "msg_id": "7000000000000000201", "sender": "成员B", "is_from_me": False, "time": "09:50", "kind": "text", "text": "较早历史消息", "quoted": None, "parsed_content": None},
            ],
        }
        cdp = _FakeCDP(eval_side_effects=metrics_seq + [collect_raw])
        res = dchat.scroll_chat_history_up(cdp, steps=1, chat_name="示例群聊", limit=20)
        self.assertTrue(res["ok"])
        self.assertEqual(res["scroll_up_steps"], 1)
        self.assertTrue(res["loaded_more"])
        self.assertEqual(res["boxes_before"], 10)
        self.assertEqual(res["boxes_after"], 20)
        # Verify chronological oldest -> newest
        self.assertEqual(res["messages"][0]["text"], "较早历史消息")
        self.assertEqual(res["messages"][1]["text"], "最新消息")
        # Verify negative wheel events (scrolling UP)
        wheel_deltas = [p["deltaY"] for m, p in cdp.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mouseWheel"]
        self.assertTrue(len(wheel_deltas) >= 3)
        self.assertTrue(all(d < 0 for d in wheel_deltas))

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_recall_refuses_other_users_message_without_right_click(self, _sleep):
        fake_messages = {
            "ok": True,
            "chat": "示例好友",
            "messages": [
                {"box_idx": 0, "msg_id": "7000000000000000301", "sender": "示例好友", "is_from_me": False, "text": "别人的消息"},
            ],
        }
        cdp = _FakeCDP()
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages):
            res = dchat.recall_message_in_open_chat(cdp, "示例好友", target_query="7000000000000000301", dry_run=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "cannot_recall_other_users_message")
        self.assertEqual(cdp.calls, [])

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_recall_dry_run_checks_menu_and_dismisses_with_escape(self, _sleep):
        fake_messages = {
            "ok": True,
            "chat": "示例好友",
            "messages": [
                {"box_idx": 0, "msg_id": "7000000000000000302", "sender": "我", "is_from_me": True, "text": "我发错啦"},
            ],
        }
        fake_menu = {
            "ok": True,
            "nonce": "tabc12345678",
            "buttons": [{"idx": 0, "label": "回复", "x": 200, "y": 200}, {"idx": 1, "label": "撤回", "x": 200, "y": 230}],
            "emojis": [],
        }
        cdp = _FakeCDP()
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages), \
             mock.patch("douyin_chat.open_message_context_menu", return_value=fake_menu), \
             mock.patch("douyin_chat.cdpmod.clear_element_tag"):
            res = dchat.recall_message_in_open_chat(cdp, "示例好友", target_query="last_me", dry_run=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["recalled"])
        self.assertTrue(res["recall_available"])
        keys = [p.get("key") for m, p in cdp.calls if m == "Input.dispatchKeyEvent"]
        self.assertIn("Escape", keys)
        # Never clicked left mouse button in dry-run
        clicks = [p for m, p in cdp.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(clicks, [])

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_ensure_conversation_open_scrolls_left_list_when_below_fold(self, _sleep):
        # 1) cur_title='', has_list=False
        # 2) exit_chat_search_mode_if_open probe -> not in search mode
        # 3) initial visible lookup -> None
        # 4) _probe_left_conversation_scroller -> scroller rect
        # 5) after 1st wheel scroll, visible lookup -> found point
        # 6) click & wait open -> has_list=True, title='示例深层会话'
        cdp = _FakeCDP(
            eval_side_effects=[
                "抖音",
                False,
                {"in_search_mode": False, "panel_vis": False, "list_hidden": False, "cancel_pt": None},
                None,
                {"px": 160.0, "py": 320.0, "scroll_top": 0, "scroll_height": 1800, "client_height": 500, "max_top": 1300, "cls": "convList"},
                {"x": 150.0, "y": 410.0},
                {"title": "示例深层会话", "has_list": True, "msg_count": 5},
            ]
        )
        res = dchat.ensure_conversation_open(cdp, "示例深层会话", max_scroll_steps=4)
        self.assertTrue(res["ok"])
        self.assertFalse(res["already_open"])
        self.assertEqual(res["found_via"], "scroll")
        self.assertEqual(res["scrolled_steps"], 1)
        wheel_deltas = [p["deltaY"] for m, p in cdp.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mouseWheel"]
        self.assertTrue(len(wheel_deltas) >= 3)
        self.assertTrue(all(d > 0 for d in wheel_deltas))

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_react_dry_run_and_unsupported_menu(self, _sleep):
        fake_messages = {
            "ok": True,
            "chat": "示例群聊",
            "messages": [
                {"box_idx": 0, "msg_id": "7000000000000000401", "sender": "成员A", "is_from_me": False, "text": "不错"},
            ],
        }
        # Unsupported menu (no emojis)
        cdp1 = _FakeCDP()
        menu_no_emoji = {
            "ok": True,
            "nonce": "tnoemoji1234",
            "buttons": [{"idx": 0, "label": "回复", "x": 200, "y": 200}],
            "emojis": [],
        }
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages), \
             mock.patch("douyin_chat.open_message_context_menu", return_value=menu_no_emoji), \
             mock.patch("douyin_chat.cdpmod.clear_element_tag"):
            r1 = dchat.react_to_message_in_open_chat(cdp1, "示例群聊", "last_other", "赞", dry_run=True)
        self.assertFalse(r1["ok"])
        self.assertFalse(r1["supported"])
        self.assertEqual(r1["error"], "chat_emoji_reaction_not_supported_in_menu")

        # Supported menu in dry-run -> matches alias & dismisses with Escape without clicking
        cdp2 = _FakeCDP()
        menu_with_emoji = {
            "ok": True,
            "nonce": "temoji123456",
            "buttons": [{"idx": 0, "label": "回复", "x": 200, "y": 200}],
            "emojis": [{"idx": 0, "label": "[微笑]", "title": "[微笑]", "x": 210, "y": 170}],
            "toggle_button": {"x": 320, "y": 170},
        }
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages), \
             mock.patch("douyin_chat.open_message_context_menu", return_value=menu_with_emoji), \
             mock.patch("douyin_chat.cdpmod.clear_element_tag"):
            r2 = dchat.react_to_message_in_open_chat(cdp2, "示例群聊", "last_other", "smile", dry_run=True)
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["supported"])
        self.assertTrue(r2["dry_run"])
        self.assertFalse(r2["reacted"])
        self.assertFalse(r2["expanded_picker"])
        clicks = [p for m, p in cdp2.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(clicks, [])

        # Emoji not in collapsed 5-item row -> expands via .PopBodyEmojiQuickReplytoggleButton, matches in full picker,
        # and in dry-run still dismisses with Escape without clicking the matched emoji cell!
        cdp3 = _FakeCDP()
        expanded_menu = {
            "buttons": [{"idx": 0, "label": "回复", "x": 200, "y": 200}],
            "emojis": [
                {"idx": 0, "label": "[微笑]", "title": "[微笑]", "x": 210, "y": 170},
                {"idx": 1, "label": "[赞]", "title": "[赞]", "x": 250, "y": 210},
            ],
            "toggle_button": {"x": 320, "y": 170},
        }
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages), \
             mock.patch("douyin_chat.open_message_context_menu", return_value=menu_with_emoji), \
             mock.patch("douyin_chat._read_open_context_menu", return_value=expanded_menu), \
             mock.patch("douyin_chat.cdpmod.clear_element_tag"):
            r3 = dchat.react_to_message_in_open_chat(cdp3, "示例群聊", "last_other", "like", dry_run=True)
        self.assertTrue(r3["ok"])
        self.assertTrue(r3["dry_run"])
        self.assertFalse(r3["reacted"])
        self.assertTrue(r3["expanded_picker"])
        self.assertEqual(r3["matched_emoji"], "[赞]")
        # Only click was on toggle button (320, 170), NEVER on emoji cell (250, 210)!
        pressed = [(p["x"], p["y"]) for m, p in cdp3.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(pressed, [(320, 170)])

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_dismiss_context_menu_neutral_click_fallback_and_finally_cleanup_item10(self, _sleep):
        # Case A: Escape closes menu cleanly -> zero neutral click needed
        cdp_ok = _FakeCDP(eval_side_effects=[{"open": False, "neutral_pt": None}])
        self.assertTrue(dchat.dismiss_context_menu(cdp_ok))
        self.assertEqual([p for m, p in cdp_ok.calls if m == "Input.dispatchMouseEvent"], [])

        # Case B: Escape leaves menu hanging open -> fallback left-click on neutral_pt closes it
        cdp_fb = _FakeCDP(
            eval_side_effects=[
                {"open": True, "neutral_pt": {"x": 500.0, "y": 16.0}},
                {"open": False, "neutral_pt": None},
            ]
        )
        self.assertTrue(dchat.dismiss_context_menu(cdp_fb))
        pressed = [(p["x"], p["y"], p.get("button")) for m, p in cdp_fb.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(pressed, [(500.0, 16.0, "left")])

        # Case C: Exception mid-flow in react_to_message_in_open_chat triggers finally menu dismissal
        fake_messages = {
            "ok": True,
            "chat": "示例群聊",
            "messages": [{"box_idx": 0, "msg_id": "7000000000000000801", "sender": "成员A", "is_from_me": False, "text": "hello"}],
        }
        fake_menu = {
            "ok": True,
            "nonce": "tboom1234567",
            "buttons": [{"idx": 0, "label": "回复", "x": 200, "y": 200}],
            "emojis": [{"idx": 0, "label": "[微笑]", "title": "[微笑]", "x": 210, "y": 170}],
            "toggle_button": None,
        }
        cdp_err = _FakeCDP()
        dismiss_spy = mock.MagicMock(return_value=True)
        clear_spy = mock.MagicMock()
        with mock.patch("douyin_chat.collect_chat_messages", return_value=fake_messages), \
             mock.patch("douyin_chat.open_message_context_menu", return_value=fake_menu), \
             mock.patch("douyin_chat.select_emoji_reaction_candidate", side_effect=RuntimeError("boom")), \
             mock.patch("douyin_chat._is_context_menu_open", return_value=True), \
             mock.patch("douyin_chat.dismiss_context_menu", dismiss_spy), \
             mock.patch("douyin_chat.cdpmod.clear_element_tag", clear_spy):
            with self.assertRaises(RuntimeError):
                dchat.react_to_message_in_open_chat(cdp_err, "示例群聊", "last_other", "微笑", dry_run=True)
        dismiss_spy.assert_called_once_with(cdp_err)
        clear_spy.assert_called_once_with(cdp_err, "tboom1234567")

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_exit_chat_search_mode_if_open_and_search_miss_cleanup_item103(self, _sleep):
        # Case A: Not in search mode -> returns False, zero clicks
        cdp_clean = _FakeCDP(
            eval_side_effects=[
                {"in_search_mode": False, "panel_vis": False, "list_hidden": False, "cancel_pt": None}
            ]
        )
        self.assertFalse(dchat.exit_chat_search_mode_if_open(cdp_clean))
        self.assertEqual(cdp_clean.calls, [])

        # Case B: Stuck in search mode -> clicks .searchSearchInputsearch_cancel and verifies exit
        cdp_stuck = _FakeCDP(
            eval_side_effects=[
                {"in_search_mode": True, "panel_vis": True, "list_hidden": True, "cancel_pt": {"x": 233.5, "y": 20.0}},
                {"in_search_mode": False, "panel_vis": False, "list_hidden": False, "cancel_pt": None},
            ]
        )
        self.assertTrue(dchat.exit_chat_search_mode_if_open(cdp_stuck))
        pressed = [(p["x"], p["y"]) for m, p in cdp_stuck.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(pressed, [(233.5, 20.0)])

        # Case C: _try_search_conversation miss MUST call exit_chat_search_mode_if_open in finally
        cdp_miss = _FakeCDP(
            eval_side_effects=[
                {"x": 120.0, "y": 30.0},  # search input found
                None,                     # _find_visible_conversation_point -> miss
            ]
        )
        exit_spy = mock.MagicMock(return_value=True)
        with mock.patch("douyin_chat.exit_chat_search_mode_if_open", exit_spy):
            res = dchat._try_search_conversation(cdp_miss, "完全不存在的会话")
        self.assertIsNone(res)
        exit_spy.assert_called_once_with(cdp_miss)


class TestDouyinCtlCliAndResilience(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctl = _load_douyin_ctl_module()

    def test_db_conn_closes_cleanly_without_resource_warning(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            _init_temp_state_db(db_path)
            with mock.patch.object(self.ctl, "STATE_DB", db_path):
                self.ctl.db_set("fsm_state", "IDLE")
                self.assertEqual(self.ctl.db_get("fsm_state"), "IDLE")
                self.ctl.log_event("INFO", "unit_test", "ok")

    def test_evaluate_chat_send_gates(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            env_path = Path(td) / "send.env"
            _init_temp_state_db(db_path)
            env_path.write_text("SEESTARS_ALLOW_SEND=0\n", encoding="utf-8")
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path):
                g1 = self.ctl.evaluate_chat_send_gates("示例群聊", send_flag=False, text="正常文本")
                self.assertIn("missing_--send_flag", g1["blocked_by"])
                self.assertIn("send.env_SEESTARS_ALLOW_SEND!=1", g1["blocked_by"])
                self.assertIn("chat_not_in_whitelist:示例群聊", g1["blocked_by"])

                # Open all 3 gates
                env_path.write_text("SEESTARS_ALLOW_SEND=1\n", encoding="utf-8")
                with self.ctl.db_conn() as con:
                    con.execute("INSERT INTO allowed_chats(chat_name, note) VALUES(?, 'test')", ("示例群聊",))
                g2 = self.ctl.evaluate_chat_send_gates("示例群聊", send_flag=True, text="正常文本")
                self.assertEqual(g2["blocked_by"], [])

                # Sensitive text still blocked even with all 3 gates open
                g3 = self.ctl.evaluate_chat_send_gates("示例群聊", send_flag=True, text="password: secret123")
                self.assertIn("sensitive_content_matched", g3["blocked_by"])

    def test_cmd_ensure_chat_and_status_chat_tab_missing(self):
        parser = self.ctl.build_parser()
        args = parser.parse_args(["ensure-chat", "--timeout", "8"])
        fake_res = {
            "ok": True,
            "created": True,
            "hydrated": True,
            "safety_hit": False,
            "target_id": "TID_CHAT_NEW",
            "url": "https://www.douyin.com/chat",
            "ms": 420.5,
        }
        buf = io.StringIO()
        with mock.patch.object(cdpmod, "ensure_chat_tab", return_value=fake_res), \
             mock.patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as cm:
                self.ctl.cmd_ensure_chat(args)
        self.assertEqual(cm.exception.code, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertTrue(out["created"])
        self.assertTrue(out["hydrated"])
        self.assertEqual(out["target_id"], "TID_CHAT_NEW")
        self.assertEqual(out["url"], "https://www.douyin.com/chat")

    def test_cmd_status_reports_chat_tab_missing_and_supports_ensure_chat_flag(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            env_path = Path(td) / "send.env"
            _init_temp_state_db(db_path)
            env_path.write_text("SEESTARS_ALLOW_SEND=0\n", encoding="utf-8")

            work_tab = {"id": "WORK_1", "url": "about:blank", "title": "", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/fake"}
            fake_cdp = _FakeCDP()
            fake_cdp.target_id = "WORK_1"
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "about:blank", "title": ""}

            parser = self.ctl.build_parser()
            # 1) Without --ensure-chat, chat_tab_missing must be True
            args1 = parser.parse_args(["status"])
            buf1 = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(self.ctl, "list_page_tabs", return_value=[work_tab]), \
                 mock.patch.object(self.ctl, "connect", side_effect=[RuntimeError("no chat"), fake_cdp]), \
                 mock.patch.object(self.ctl, "check_page_health", return_value=fake_health), \
                 mock.patch.object(self.ctl, "run_sh", return_value=""), \
                 mock.patch("sys.stdout", buf1):
                with self.assertRaises(SystemExit) as cm1:
                    self.ctl.cmd_status(args1)
            self.assertEqual(cm1.exception.code, 0)
            out1 = json.loads(buf1.getvalue())
            self.assertTrue(out1["chat_tab_missing"])

            # 2) With --ensure-chat, ensure_chat_tab is called before listing tabs
            chat_tab = {"id": "CHAT_1", "url": "https://www.douyin.com/chat", "title": "抖音", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/chat"}
            fake_chat_cdp = _FakeCDP()
            fake_chat_cdp.target_id = "CHAT_1"
            args2 = parser.parse_args(["status", "--ensure-chat"])
            buf2 = io.StringIO()
            ensure_mock = mock.MagicMock(return_value={"ok": True, "created": True, "hydrated": True, "target_id": "CHAT_1", "url": "https://www.douyin.com/chat", "ms": 300.0})
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(cdpmod, "ensure_chat_tab", ensure_mock), \
                 mock.patch.object(self.ctl, "list_page_tabs", return_value=[chat_tab, work_tab]), \
                 mock.patch.object(self.ctl, "connect", return_value=fake_chat_cdp), \
                 mock.patch.object(self.ctl, "check_page_health", return_value=fake_health), \
                 mock.patch.object(self.ctl, "run_sh", return_value=""), \
                 mock.patch("sys.stdout", buf2):
                with self.assertRaises(SystemExit) as cm2:
                    self.ctl.cmd_status(args2)
            self.assertEqual(cm2.exception.code, 0)
            ensure_mock.assert_called_once()
            out2 = json.loads(buf2.getvalue())
            self.assertFalse(out2["chat_tab_missing"])
            self.assertTrue(out2["ensure_chat"]["created"])

    def test_cmd_reply_image_dry_run_never_uploads(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "state.db"
            env_path = td_path / "send.env"
            img_path = td_path / "sample.png"
            _init_temp_state_db(db_path)
            env_path.write_text("SEESTARS_ALLOW_SEND=0\n", encoding="utf-8")
            img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"Z" * 32)

            fake_cdp = _FakeCDP(
                eval_side_effects=[
                    {"found": True, "selector": '.MsgInputFileUploadim-saas-fileUploader input.semi-upload-hidden-input[type="file"]', "accept": "", "disabled": False},
                ],
                call_responses={
                    "Page.captureScreenshot": {"data": "ZmFrZQ=="},
                },
            )
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "示例好友"}
            parser = self.ctl.build_parser()
            args = parser.parse_args(["reply", "--chat", "示例好友", "--image", str(img_path)])
            buf = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "SEND_ENV_FILE", env_path), \
                 mock.patch.object(self.ctl, "connect_chat_hydrated", return_value=(fake_cdp, {"created": False})), \
                 mock.patch.object(self.ctl, "check_page_health", return_value=fake_health), \
                 mock.patch.object(self.ctl.douyin_chat, "ensure_conversation_open", return_value={"ok": True, "already_open": True}), \
                 mock.patch("sys.stdout", buf):
                with self.assertRaises(SystemExit) as cm:
                    self.ctl.cmd_reply(args)
            self.assertEqual(cm.exception.code, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertTrue(out["dry_run"])
            self.assertFalse(out["sent"])
            self.assertFalse(out["image_staged"])
            self.assertIn("missing_--send_flag", out["blocked_by"])
            called_methods = [m for m, _ in fake_cdp.calls]
            self.assertNotIn("DOM.setFileInputFiles", called_methods)

    @mock.patch("douyin_chat.time.sleep", return_value=None)
    def test_cmd_dm_user_parks_work_tab_before_connecting_chat_on_redirect(self, _sleep):
        """Regression for #21: if clicking 私信 redirects work Tab to /chat, park work Tab BEFORE connect_chat_hydrated."""
        call_order = []

        work_cdp = _FakeCDP(
            eval_side_effects=[
                "示例博主主页",
                "https://www.douyin.com/chat?target_uid=123",
            ]
        )
        work_cdp.role = "work"
        work_cdp.target_id = "WORK_TID_1"
        work_cdp.pause_media = lambda: 0

        chat_cdp = _FakeCDP(
            eval_side_effects=[
                "示例博主",
                "https://www.douyin.com/chat?target_uid=123",
            ]
        )
        chat_cdp.role = "chat"
        chat_cdp.target_id = "CHAT_TID_REAL"
        chat_cdp.tab_url = "https://www.douyin.com/chat"

        def _fake_park(c, work_target_id="", **kwargs):
            call_order.append(("park_work", work_target_id))
            return {"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}

        def _fake_connect_chat(bring_to_front=True, timeout=12.0):
            call_order.append(("connect_chat_hydrated", bring_to_front))
            return chat_cdp, {"ok": True, "created": False, "hydrated": True}

        parser = self.ctl.build_parser()
        args = parser.parse_args(["dm-user", "MS4wLjABAAAA_test_uid", "--wait", "0.1"])
        buf = io.StringIO()
        with mock.patch.object(self.ctl.time, "sleep", return_value=None), \
             mock.patch.object(self.ctl, "connect", return_value=work_cdp), \
             mock.patch.object(self.ctl, "list_page_tabs", return_value=[{"id": "WORK_TID_1", "url": "https://www.douyin.com/user/MS4wLjABAAAA_test_uid"}]), \
             mock.patch.object(self.ctl, "human_move_and_click"), \
             mock.patch.object(self.ctl, "connect_chat_hydrated", side_effect=_fake_connect_chat), \
             mock.patch.object(self.ctl, "_ensure_chat_tab", return_value={"ok": True, "hydrated": True}), \
             mock.patch.object(cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False}), \
             mock.patch.object(cdpmod, "park_work_and_refocus_chat", side_effect=_fake_park), \
             mock.patch.object(self.ctl.douyin_chat, "locate_profile_dm_button", return_value={"found": True, "text": "私信", "tag": "BUTTON", "href": "", "target_attr": "", "x": 300.0, "y": 240.0}), \
             mock.patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as cm:
                self.ctl.cmd_dm_user(args)

        self.assertEqual(cm.exception.code, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "handed_off_to_chat_tab")
        # Crucial invariant: work Tab parked FIRST, before connect_chat_hydrated, and not double-parked in finally
        self.assertEqual(
            call_order,
            [("park_work", "WORK_TID_1"), ("connect_chat_hydrated", True)],
        )

    def test_cmd_dm_user_polls_for_delayed_profile_hydration(self):
        work_cdp = _FakeCDP(
            eval_side_effects=[
                "示例博主主页",
                "https://www.douyin.com/user/MS4wLjABAAAA_test_uid",
            ]
        )
        work_cdp.role = "work"
        work_cdp.target_id = "WORK_TID_2"
        work_cdp.pause_media = lambda: 0

        locate_results = iter([
            {"found": True, "hydrated": False, "text": "私信", "tag": "BUTTON", "x": 320.0, "y": 240.0},
            {"found": False},
            {"found": True, "hydrated": True, "text": "私信", "tag": "BUTTON", "href": "", "target_attr": "", "x": 320.0, "y": 240.0},
        ])
        parser = self.ctl.build_parser()
        args = parser.parse_args(["dm-user", "MS4wLjABAAAA_test_uid", "--wait", "0.1"])
        buf = io.StringIO()
        with mock.patch.object(self.ctl.time, "sleep", return_value=None), \
             mock.patch.object(self.ctl, "connect", return_value=work_cdp), \
             mock.patch.object(self.ctl, "list_page_tabs", return_value=[{"id": "WORK_TID_2", "url": "https://www.douyin.com/user/MS4wLjABAAAA_test_uid"}]), \
             mock.patch.object(self.ctl, "human_move_and_click"), \
             mock.patch.object(cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False}), \
             mock.patch.object(cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(self.ctl.douyin_chat, "locate_profile_dm_button", side_effect=lambda _c: next(locate_results)) as m_loc, \
             mock.patch.object(self.ctl.douyin_chat, "inspect_inline_dm_drawer", return_value={"open": True, "kind": "im_dialog"}), \
             mock.patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as cm:
                self.ctl.cmd_dm_user(args)

        self.assertEqual(cm.exception.code, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "im_dialog")
        self.assertEqual(m_loc.call_count, 3)

    def test_check_page_health_delegates_cookie_retry_and_visible_modal_bug6(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            _init_temp_state_db(db_path)
            # Attempt 1 empty cookies, attempt 2 has sessionid; loginModal=False -> stays logged_in, NOT paused
            cookie_responses = iter([
                {"cookies": []},
                {"cookies": [{"name": "sessionid", "value": "x"}]},
            ])
            cdp = _FakeCDP(
                eval_side_effects=[
                    {
                        "url": "https://www.douyin.com/search/python?type=user",
                        "title": "搜索",
                        "hasCaptchaText": False,
                        "visibleCaptchaBoxes": 0,
                        "loginModal": False,
                        "videoCount": 0,
                        "playingVideos": 0,
                    }
                ],
                call_responses={"Network.getCookies": lambda _p: next(cookie_responses)},
            )
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(cdpmod.time, "sleep", return_value=None):
                health = self.ctl.check_page_health(cdp)
                self.assertTrue(health["logged_in"])
                self.assertTrue(health["has_login_cookie"])
                self.assertFalse(health["captcha_detected"])
                self.assertEqual(self.ctl.db_get("fsm_state", "IDLE"), "IDLE")

            # Visible blocking loginModal=True pauses FSM even with cookie
            cdp2 = _FakeCDP(
                eval_side_effects=[
                    {
                        "url": "https://www.douyin.com/chat",
                        "title": "抖音",
                        "hasCaptchaText": False,
                        "visibleCaptchaBoxes": 0,
                        "loginModal": True,
                        "videoCount": 0,
                        "playingVideos": 0,
                    }
                ],
                call_responses={"Network.getCookies": {"cookies": [{"name": "sessionid", "value": "x"}]}},
            )
            with mock.patch.object(self.ctl, "STATE_DB", db_path):
                health2 = self.ctl.check_page_health(cdp2)
                self.assertFalse(health2["logged_in"])
                self.assertEqual(self.ctl.db_get("fsm_state", "IDLE"), "PAUSED_FOR_HUMAN")

    def test_cmd_check_inbox_separates_streak_from_unread_item1(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            _init_temp_state_db(db_path)
            captured_js = []
            fake_dom = {
                "headerBadges": [],
                "conversations": [
                    {"name": "示例群聊", "unread": "", "muted_unread": False, "heat_days": 146, "is_group": True, "time": "19:20", "preview": "示例成员: 晚安"},
                    {"name": "示例好友", "unread": "2", "muted_unread": False, "heat_days": None, "is_group": False, "time": "19:21", "preview": "在吗"},
                ],
            }
            fake_cdp = _FakeCDP(
                eval_side_effects=[
                    {"in_search_mode": False, "panel_vis": False, "list_hidden": False, "cancel_pt": None},
                    lambda expr: (captured_js.append(expr) or fake_dom),
                ]
            )
            fake_cdp.pause_media = lambda: 0
            fake_health = {"logged_in": True, "captcha_detected": False, "url": "https://www.douyin.com/chat", "title": "抖音"}
            parser = self.ctl.build_parser()
            args = parser.parse_args(["check-inbox"])
            buf = io.StringIO()
            with mock.patch.object(self.ctl, "STATE_DB", db_path), \
                 mock.patch.object(self.ctl, "connect_chat_hydrated", return_value=(fake_cdp, {"created": False})), \
                 mock.patch.object(self.ctl, "check_page_health", return_value=fake_health), \
                 mock.patch.object(self.ctl, "open_im_drawer", return_value=True), \
                 mock.patch("sys.stdout", buf):
                with self.assertRaises(SystemExit) as cm:
                    self.ctl.cmd_check_inbox(args)
            self.assertEqual(cm.exception.code, 0)
            self.assertEqual(len(captured_js), 1)
            js_src = captured_js[0]
            # Verify live-verified semantic selectors & absence of detached cloneNode / l[1] / _badgeCount bugs
            self.assertIn('.conversationConversationItemwrapper[data-e2e="conversation-item"]', js_src)
            self.assertIn('.conversationConversationItemtitle', js_src)
            self.assertIn('.ConversationItemTagNextToTitletimeStr', js_src)
            self.assertIn('.ConversationItemDeschintWrapper', js_src)
            self.assertIn('.ConversationItemUnReadCountim-saas-unreadCountBadge', js_src)
            self.assertIn('.ConversationItemUnReadCountmutedUnreadBadge', js_src)
            self.assertIn('.commonStreaknormalText', js_src)
            self.assertNotIn('cloneNode', js_src)
            self.assertNotIn('.ConversationItemTagNextToTitlewrapper', js_src)
            self.assertNotIn('_badgeCount', js_src)
            self.assertNotIn('timeIdx === 2', js_src)

            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertEqual(len(out["conversations"]), 2)
            self.assertEqual(out["conversations"][0]["name"], "示例群聊")
            self.assertEqual(out["conversations"][0]["unread"], "")
            self.assertEqual(out["conversations"][0]["heat_days"], 146)
            self.assertFalse(out["conversations"][0]["muted_unread"])
            self.assertEqual(out["conversations"][1]["unread"], "2")

    def test_cli_parser_registration_smoke(self):
        parser = self.ctl.build_parser()

        # Core & chat subcommands
        a_status = parser.parse_args(["status", "--ensure-chat"])
        self.assertTrue(a_status.ensure_chat)

        a_echat = parser.parse_args(["ensure-chat", "--timeout", "10"])
        self.assertEqual(a_echat.timeout, 10.0)
        self.assertTrue(a_echat.wait_hydrated)

        a_rchat = parser.parse_args(["read-chat", "示例群聊", "--scroll-up", "3", "--limit", "40"])
        self.assertEqual(a_rchat.chat, "示例群聊")
        self.assertEqual(a_rchat.scroll_up, 3)
        self.assertEqual(a_rchat.limit, 40)

        a_reply_img = parser.parse_args(["reply", "--chat", "示例好友", "--image", "/tmp/demo.png"])
        self.assertEqual(a_reply_img.text, "")
        self.assertEqual(a_reply_img.image, "/tmp/demo.png")
        self.assertFalse(a_reply_img.send)

        a_say_img = parser.parse_args(["say", "示例好友", "--image", "/tmp/demo.png"])
        self.assertEqual(a_say_img.text, "")
        self.assertEqual(a_say_img.image, "/tmp/demo.png")
        self.assertTrue(a_say_img.send)

        a_creact = parser.parse_args(["chat-react", "示例群聊", "--target", "last_other", "--emoji", "赞"])
        self.assertEqual(a_creact.target, "last_other")
        self.assertEqual(a_creact.emoji, "赞")
        self.assertFalse(a_creact.send)

        a_crecall = parser.parse_args(["chat-recall", "示例好友", "--target", "last_me"])
        self.assertEqual(a_crecall.target, "last_me")
        self.assertFalse(a_crecall.send)

        a_dm = parser.parse_args(["dm-user", "MS4wLjABAAAA_test_uid"])
        self.assertEqual(a_dm.target, "MS4wLjABAAAA_test_uid")
        self.assertFalse(a_dm.no_park)

        # Wired peer module subcommands & new flags
        a_read = parser.parse_args(["read", "7000000000000000001", "--comments-only", "--timeout", "30", "--heartbeat", "3"])
        self.assertTrue(a_read.comments_only)
        self.assertEqual(a_read.timeout, 30.0)
        self.assertEqual(a_read.heartbeat, 3.0)

        a_comments = parser.parse_args(["comments", "7000000000000000001", "--limit", "25", "--with-replies", "--replies-of", "7000000000000000010"])
        self.assertEqual(a_comments.limit, 25)
        self.assertTrue(a_comments.with_replies)
        self.assertEqual(a_comments.replies_of, "7000000000000000010")

        a_comment_reply = parser.parse_args([
            "comment", "7000000000000000001", "--text", "赞同",
            "--reply-to", "7000000000000000010", "--type", "article", "--timeout", "30", "--heartbeat", "5",
        ])
        self.assertEqual(a_comment_reply.reply_to, "7000000000000000010")
        self.assertEqual(a_comment_reply.type, "article")
        self.assertEqual(a_comment_reply.timeout, 30.0)
        self.assertEqual(a_comment_reply.heartbeat, 5.0)
        self.assertFalse(a_comment_reply.send)

        a_clike = parser.parse_args([
            "comment-like", "7000000000000000001", "--cid", "7000000000000000010",
            "--task-id", "t1", "--type", "article", "--timeout", "30", "--heartbeat", "4",
        ])
        self.assertEqual(a_clike.cid, "7000000000000000010")
        self.assertEqual(a_clike.type, "article")
        self.assertEqual(a_clike.timeout, 30.0)
        self.assertEqual(a_clike.heartbeat, 4.0)
        self.assertFalse(a_clike.send)

        a_like_art = parser.parse_args(["like", "7000000000000000001", "--type", "article"])
        self.assertEqual(a_like_art.type, "article")

        a_fav_art = parser.parse_args(["favorite", "7000000000000000001", "--type", "article"])
        self.assertEqual(a_fav_art.type, "article")

        a_eng_art = parser.parse_args(["engage", "7000000000000000001", "--like", "--type", "article"])
        self.assertEqual(a_eng_art.type, "article")

        a_search_user = parser.parse_args(["search", "测试用户", "--type", "user", "--limit", "5"])
        self.assertEqual(a_search_user.search_type, "user")

        a_profile_tab = parser.parse_args(["profile", "self", "--tab", "likes", "--limit", "5"])
        self.assertEqual(a_profile_tab.tab, "likes")

        a_notif = parser.parse_args(["notifications", "--category", "comment", "--limit", "10", "--unread-only"])
        self.assertEqual(a_notif.category, "comment")
        self.assertTrue(a_notif.unread_only)

        a_follow = parser.parse_args(["follow", "MS4wLjABAAAA_test_uid", "--unfollow", "--task-id", "f1"])
        self.assertTrue(a_follow.unfollow)
        self.assertFalse(a_follow.send)

        # Verify every registered subcommand can format --help cleanly without crashing
        subparsers_actions = [a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)]
        self.assertTrue(subparsers_actions)
        sub_map = subparsers_actions[0].choices
        for required_cmd in (
            "status", "ensure-chat", "check-inbox", "read-chat", "reply", "say",
            "chat-react", "chat-recall", "dm-user",
            "read", "comments", "comment", "like", "favorite", "comment-like",
            "feed", "profile", "search", "notifications", "follow", "engage", "fsm",
        ):
            self.assertIn(required_cmd, sub_map)
            help_txt = sub_map[required_cmd].format_help()
            self.assertTrue(len(help_txt) > 10)


if __name__ == "__main__":
    unittest.main()
