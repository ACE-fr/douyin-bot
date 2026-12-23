#!/usr/bin/env python3
"""
Offline unit tests for douyin_share.py (`douyin-ctl.py share`).
Zero network calls, zero live browser writes, isolated temporary SQLite DB & send.env.
"""
from __future__ import annotations

import argparse
import base64
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

BIN_DIR = Path(__file__).resolve().parent.parent / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import douyin_actions as da  # noqa: E402
import douyin_cdp as cdpmod  # noqa: E402
import douyin_share as ds  # noqa: E402
from douyin_bot.runtime import diag as diag_rt  # noqa: E402
from douyin_bot.runtime import safety as safety_rt  # noqa: E402


def _load_ctl_module():
    spec = importlib.util.spec_from_file_location("douyin_ctl_mod_for_share_test", BIN_DIR / "douyin-ctl.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_args(**overrides) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    ds.add_share_arguments(parser)
    args = parser.parse_args([])
    for k, v in overrides.items():
        setattr(args, k, v)
    return args


def _init_temp_state_db(
    db_path: Path,
    allowed_chats: Optional[List[str]] = None,
    fsm_state: str = "IDLE",
) -> None:
    with cdpmod.open_db(db_path) as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS patrol_state (
              key TEXT PRIMARY KEY,
              value TEXT,
              updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              level TEXT,
              action TEXT,
              detail TEXT,
              created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS allowed_chats (
              chat_name TEXT PRIMARY KEY,
              note TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS write_fuse_log (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              action_type TEXT NOT NULL,
              target_key TEXT DEFAULT '',
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        con.execute("INSERT OR REPLACE INTO patrol_state(key, value) VALUES('fsm_state', ?)", (fsm_state,))
        for name in (allowed_chats or []):
            con.execute("INSERT OR REPLACE INTO allowed_chats(chat_name, note) VALUES(?, 'test')", (name,))
    da.init_schema(db_path)


def _write_send_env(env_path: Path, allow_send: bool = True, extra: str = "") -> None:
    lines = [f"SEESTARS_ALLOW_SEND={'1' if allow_send else '0'}"]
    if extra:
        lines.append(extra)
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class FakeShareCDP:
    """Deterministic fake CDPClient recording clicks, hovers, keys, screenshots, and close."""

    def __init__(
        self,
        url: str = "https://www.douyin.com/video/7000000000000000001",
        account_cookie_uid: str = "a1b2c3d4e5f60718293a4b5c6d7e8f90",
        send_events_on_click: Optional[List[Dict[str, Any]]] = None,
        response_bodies: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self.role = "work"
        self.target_id = "fake-work-tid"
        self.url = url
        self.account_cookie_uid = account_cookie_uid
        self.events: List[Dict[str, Any]] = []
        self.calls: List[tuple] = []
        self.human_clicks: List[tuple] = []
        self.click_points: List[tuple] = []
        self.eval_exprs: List[str] = []
        self.keys: List[str] = []
        self.inserted_texts: List[str] = []
        self.mouse_moves: List[tuple] = []
        self.screenshots: List[str] = []
        self.closed = False
        self._send_events_on_click = list(send_events_on_click or [])
        self._response_bodies = dict(response_bodies or {})

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Dict[str, Any]:
        params = params or {}
        self.calls.append((method, params))
        if method == "Input.dispatchMouseEvent":
            if params.get("type") == "mouseMoved":
                self.mouse_moves.append((params.get("x"), params.get("y")))
            return {}
        if method == "Input.insertText":
            self.inserted_texts.append(str(params.get("text") or ""))
            return {}
        if method == "Network.getCookies":
            cookies = []
            if self.account_cookie_uid:
                cookies.append({"name": "uid_tt", "value": self.account_cookie_uid})
                cookies.append({"name": "sessionid", "value": "sess_test_1"})
            return {"cookies": cookies}
        if method == "Network.getResponseBody":
            rid = params.get("requestId", "")
            return self._response_bodies.get(rid, {"body": "", "base64Encoded": False})
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(b"\xff\xd8\xff\xe0FAKEJPEG").decode("ascii")}
        return {}

    def bring_to_front(self) -> None:
        self.calls.append(("Page.bringToFront", {}))

    def pump_events(self, duration: float = 0.25) -> None:
        pass

    def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 15.0) -> Any:
        self.eval_exprs.append(expr)
        if "location.href" in expr and len(expr) < 40:
            return self.url
        if "video-share-icon-container" in expr and "getBoundingClientRect" in expr and "some(" in expr:
            return True
        if "video,audio" in expr and "m.pause" in expr:
            return True
        if "parent-route-container" in expr:
            return True
        return True

    def call_js_fn(self, fn_decl: str, args: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Any:
        return self.eval_js(fn_decl, timeout=timeout)

    def call_js_file(self, js_name: str, args: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Any:
        return self.eval_js(js_name, timeout=timeout)

    def human_click(self, x: float, y: float, button: str = "left", click_count: int = 1, jitter: bool = True) -> None:
        self.human_clicks.append((x, y))
        if self._send_events_on_click:
            self.events.extend(self._send_events_on_click)
            self._send_events_on_click = []

    def click_point(self, x: float, y: float) -> None:
        self.click_points.append((x, y))
        self.human_click(x, y)

    def dispatch_key(self, key: str, code: Optional[str] = None, key_code: Optional[int] = None, modifiers: int = 0) -> None:
        self.keys.append(key)

    def pause_media(self) -> int:
        return 1

    def capture_jpeg(self, out_path, quality: int = 75, clip=None) -> Dict[str, Any]:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        data = b"\xff\xd8\xff\xe0FAKEJPEG"
        p.write_bytes(data)
        self.screenshots.append(str(p))
        return {"path": str(p), "screenshot_path": str(p), "bytes": len(data), "sha256": "0123456789abcdef"}

    def close(self) -> None:
        self.closed = True


def _sample_trigger_loc(page_type: str = "video", top: float = 637.1) -> Dict[str, Any]:
    e2e = "video-player-share" if page_type == "note" else "video-share-icon-container"
    return {
        "found": True,
        "idx": 0,
        "e2e": e2e,
        "selector": f'[data-e2e="{e2e}"]',
        "target_nonce": "ttrig1234567",
        "rect": {"x": 401.0, "y": top, "width": 72.0, "height": 46.0, "top": top, "bottom": top + 46.0, "left": 401.0, "right": 473.0},
        "hover_point": {"x": 422.0, "y": top + 21.0},
        "positioning": {"needs_scroll": False, "scroll_block": None, "upward_headroom_ok": True},
        "occlusion": {"ok": True, "inside": True, "in_header": False, "hit_is_login_or_captcha": False},
        "scrolled": False,
    }


def _sample_popover_open(rows: List[Dict[str, Any]], has_note_input: bool = False, clipped_top: bool = False) -> Dict[str, Any]:
    top = -80.0 if clipped_top else 160.0
    return {
        "open": True,
        "clipping": {
            "ok": not clipped_top,
            "clipped_top": clipped_top,
            "clipped_bottom": False,
            "top_overflow_px": 80.0 if clipped_top else 0.0,
            "top": top,
            "bottom": top + 468.0,
            "width": 300.0,
            "height": 468.0,
            "reason": "clipped_above_viewport" if clipped_top else "fully_visible",
        },
        "spotlight_xhr_captured": True,
        "snapshot": {
            "open": True,
            "viewport": {"width": 1280.0, "height": 720.0},
            "popover_rect": {"x": 380.0, "y": top, "width": 300.0, "height": 468.0, "top": top, "bottom": top + 468.0, "left": 380.0, "right": 680.0},
            "has_header": True,
            "has_note_input": has_note_input,
            "search_input": {"found": True, "visible": True, "placeholder": "搜索", "value": "", "rect": {"x": 396.0, "y": top + 16.0, "width": 268.0, "height": 32.0}},
            "row_count": len(rows),
            "rows": rows,
        },
    }


def _sample_row(idx: int, name: str, already_shared: bool = False, cid: str = "") -> Dict[str, Any]:
    return {
        "idx": idx,
        "name": name,
        "subtext": "",
        "button_text": "已分享" if already_shared else "分享",
        "already_shared": already_shared,
        "disabled": already_shared,
        "is_group": False,
        "conversation_id": cid,
        "uid": "",
        "row_rect": {"x": 390.0, "y": 240.0 + idx * 58.0, "width": 280.0, "height": 58.0, "top": 240.0 + idx * 58.0, "bottom": 298.0 + idx * 58.0, "left": 390.0, "right": 670.0},
        "button_rect": {"x": 592.0, "y": 253.0 + idx * 58.0, "width": 68.0, "height": 32.0, "top": 253.0 + idx * 58.0, "bottom": 285.0 + idx * 58.0, "left": 592.0, "right": 660.0},
        "button_in_viewport": True,
    }


def _sample_btn_loc(already_shared: bool = False, occ_ok: bool = True, hit_login: bool = False) -> Dict[str, Any]:
    return {
        "found": True,
        "target_nonce": "tbtn98765432",
        "rect": {"x": 592.0, "y": 253.0, "width": 68.0, "height": 32.0, "top": 253.0, "bottom": 285.0, "left": 592.0, "right": 660.0},
        "click_point": {"x": 626.0, "y": 269.0},
        "button_text": "已分享" if already_shared else "分享",
        "already_shared": already_shared,
        "disabled": already_shared,
        "scrolled_inner": False,
        "occlusion": {
            "ok": occ_ok,
            "inside": occ_ok,
            "in_header": False,
            "hit_is_login_or_captcha": hit_login,
            "hit_tag": "DIV",
        },
    }


# ---------------------------------------------------------------------------
# 1. Target Parsing, /chat Refusal, --note Sensitive Filter, Whitelist
# ---------------------------------------------------------------------------

class TestTargetAndInputValidation(unittest.TestCase):
    def test_parse_target_variants_and_chat_refusal(self):
        self.assertEqual(
            ds.parse_target("7000000000000000001", "auto"),
            ("https://www.douyin.com/video/7000000000000000001", "7000000000000000001", "auto"),
        )
        self.assertEqual(
            ds.parse_target("https://www.douyin.com/note/7000000000000000002", "auto"),
            ("https://www.douyin.com/note/7000000000000000002", "7000000000000000002", "note"),
        )
        self.assertEqual(
            ds.parse_target("https://www.douyin.com/slides/7000000000000000003", "auto"),
            ("https://www.douyin.com/note/7000000000000000003", "7000000000000000003", "note"),
        )
        self.assertEqual(
            ds.parse_target("https://www.douyin.com/article/7000000000000000004", "auto"),
            ("https://www.douyin.com/article/7000000000000000004", "7000000000000000004", "article"),
        )
        self.assertEqual(
            ds.parse_target("https://v.douyin.com/testShortCode/", "auto"),
            ("https://v.douyin.com/testShortCode/", None, "auto"),
        )

        # Hard-refuse /chat URLs
        for chat_u in ("https://www.douyin.com/chat", "https://www.douyin.com/chat/12345"):
            with self.assertRaises(ValueError) as ctx:
                ds.parse_target(chat_u, "auto")
            self.assertEqual(str(ctx.exception), "refused_chat_url_on_work_tab")

        # Refuse non-Douyin URL
        with self.assertRaises(ValueError):
            ds.parse_target("https://example.com/video/7000000000000000001", "auto")

    def test_run_share_static_validation_exit_2(self):
        # /chat refusal -> exit 2
        res, code = ds.run_share(_make_args(target_pos="https://www.douyin.com/chat", to="测试好友"))
        self.assertEqual(code, ds.EXIT_INVALID_ARG)
        self.assertEqual(res["error"], "refused_chat_url_on_work_tab")

        # Missing --to -> exit 2
        res2, code2 = ds.run_share(_make_args(target_pos="7000000000000000001", to="   "))
        self.assertEqual(code2, ds.EXIT_INVALID_ARG)
        self.assertEqual(res2["error"], "missing_--to_recipient")

        # --send without --task-id -> exit 2
        res3, code3 = ds.run_share(_make_args(target_pos="7000000000000000001", to="测试好友", send=True, task_id=""))
        self.assertEqual(code3, ds.EXIT_INVALID_ARG)
        self.assertEqual(res3["error"], "missing_--task-id_required_for_--send")

        # Sensitive --note -> exit 2
        res4, code4 = ds.run_share(_make_args(
            target_pos="7000000000000000001",
            to="测试好友",
            note="密码: supersecret",
        ))
        self.assertEqual(code4, ds.EXIT_INVALID_ARG)
        self.assertEqual(res4["error"], "sensitive_content_matched")

    def test_validate_share_note_sensitive_patterns_and_extra_regex(self):
        self.assertEqual(ds.validate_share_note(""), (True, None))
        self.assertEqual(ds.validate_share_note("这条视频太有意思了！"), (True, None))
        self.assertFalse(ds.validate_share_note("x" * (ds.MAX_NOTE_CHARS + 1))[0])

        for bad in (
            "内网 100.64.0.1",  # pii-check: ignore (synthetic RFC6598 test fixture)
            "私有 192.168.1.5",  # pii-check: ignore (synthetic RFC1918 test fixture)
            "文件 /var/lib/seestars/state.db",
            "密钥 tskey-fake123456",
            "验证码: 123456",
        ):
            ok, err = ds.validate_share_note(bad)
            self.assertFalse(ok, msg=f"Should reject sensitive note: {bad}")
            self.assertEqual(err, "sensitive_content_matched")

        with tempfile.TemporaryDirectory() as td:
            env_f = Path(td) / "send.env"
            _write_send_env(env_f, allow_send=True, extra="SEESTARS_EXTRA_SENSITIVE_REGEX=SECRET_CODENAME_42")
            self.assertEqual(
                ds.validate_share_note("请勿发送 SECRET_CODENAME_42", send_env_file=env_f),
                (False, "sensitive_content_matched"),
            )

    def test_whitelist_exact_wildcard_and_missing(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "state.db"
            # Missing DB fails closed
            self.assertFalse(ds.check_recipient_whitelist("测试好友", db_path=db)["allowed"])

            _init_temp_state_db(db, allowed_chats=["测试好友", "示例群聊"])
            r_ok = ds.check_recipient_whitelist("  测试好友  ", db_path=db)
            self.assertTrue(r_ok["allowed"])
            self.assertEqual(r_ok["matched_entry"], "测试好友")
            self.assertFalse(r_ok["wildcard"])

            r_no = ds.check_recipient_whitelist("陌生人", db_path=db)
            self.assertFalse(r_no["allowed"])
            self.assertEqual(r_no["reason"], "not_in_whitelist")

            # Wildcard '*' matches any recipient
            db_star = Path(td) / "state_star.db"
            _init_temp_state_db(db_star, allowed_chats=["*"])
            r_star = ds.check_recipient_whitelist("任意好友", db_path=db_star)
            self.assertTrue(r_star["allowed"])
            self.assertTrue(r_star["wildcard"])
            self.assertEqual(r_star["matched_entry"], "*")


# ---------------------------------------------------------------------------
# 2. Recipient Matching, Trigger Selection, Upward Popover Clipping Guard
# ---------------------------------------------------------------------------

class TestRecipientMatchingAndPositioning(unittest.TestCase):
    def test_select_share_recipient_candidate_exact_ci_group_ambiguous_missing(self):
        rows = [
            _sample_row(0, "  测试好友\u200b "),
            _sample_row(1, "测试好友Pro"),
            _sample_row(2, "Alice"),
            _sample_row(3, "示例群聊 (5)"),
        ]

        # Exact trimmed match beats partial sibling ("测试好友Pro")
        m1 = ds.select_share_recipient_candidate(rows, "测试好友")
        self.assertTrue(m1["found"])
        self.assertEqual(m1["match_type"], "exact")
        self.assertEqual(m1["matched"]["idx"], 0)

        # Case-insensitive exact match
        m2 = ds.select_share_recipient_candidate(rows, "alice")
        self.assertTrue(m2["found"])
        self.assertEqual(m2["match_type"], "exact_ci")
        self.assertEqual(m2["matched"]["idx"], 2)

        # Group member count suffix match
        m3 = ds.select_share_recipient_candidate(rows, "示例群聊")
        self.assertTrue(m3["found"])
        self.assertEqual(m3["match_type"], "exact_group_base")
        self.assertEqual(m3["matched"]["idx"], 3)

        # Single partial-only match MUST be rejected (never silently bypasses whitelist!)
        m_partial = ds.select_share_recipient_candidate([_sample_row(0, "测试好友Pro")], "测试好友")
        self.assertFalse(m_partial["found"])
        self.assertEqual(m_partial["reason"], "recipient_no_exact_match")

        # Ambiguous exact duplicate (without shared conversation_id) MUST be rejected!
        dup_rows = [_sample_row(0, "同名好友", cid="c1"), _sample_row(1, "同名好友", cid="c2")]
        m_amb_exact = ds.select_share_recipient_candidate(dup_rows, "同名好友")
        self.assertFalse(m_amb_exact["found"])
        self.assertTrue(m_amb_exact["ambiguous"])
        self.assertIn("ambiguous_exact_recipient", m_amb_exact["reason"])

        # Identical conversation_id duplicate collapses cleanly
        same_id_rows = [_sample_row(0, "同名好友", cid="c1"), _sample_row(1, "同名好友", cid="c1")]
        m_dedup = ds.select_share_recipient_candidate(same_id_rows, "同名好友")
        self.assertTrue(m_dedup["found"])

        # Ambiguous partial matches rejected with ambiguous=True
        m_amb_part = ds.select_share_recipient_candidate(
            [_sample_row(0, "测试好友A"), _sample_row(1, "测试好友B")],
            "测试好友",
        )
        self.assertFalse(m_amb_part["found"])
        self.assertTrue(m_amb_part["ambiguous"])

        # Missing recipient
        m_miss = ds.select_share_recipient_candidate(rows, "不存在的用户")
        self.assertFalse(m_miss["found"])
        self.assertFalse(m_miss["ambiguous"])
        self.assertEqual(m_miss["reason"], "recipient_not_found")

    def test_upward_clipping_positioning_never_uses_center_block(self):
        vp = {"width": 1280.0, "height": 720.0}

        # Natural /video/ bottom action bar at y=637.1 -> safe! No scroll!
        pos_ok = ds.evaluate_trigger_position_for_upward_popover(
            {"x": 401.0, "y": 637.1, "width": 72.0, "height": 46.0, "top": 637.1, "bottom": 683.1, "left": 401.0, "right": 473.0},
            viewport=vp,
            page_type="video",
        )
        self.assertFalse(pos_ok["needs_scroll"])
        self.assertIsNone(pos_ok["scroll_block"])
        self.assertTrue(pos_ok["upward_headroom_ok"])

        # Trigger scrolled too high (y=360.0) -> would clip upward 468px popover off top!
        # MUST use block='end' (NEVER 'center'!) and negative scroll_delta
        pos_high = ds.evaluate_trigger_position_for_upward_popover(
            {"x": 401.0, "y": 360.0, "width": 72.0, "height": 46.0, "top": 360.0, "bottom": 406.0, "left": 401.0, "right": 473.0},
            viewport=vp,
            page_type="video",
        )
        self.assertTrue(pos_high["needs_scroll"])
        self.assertEqual(pos_high["scroll_block"], "end")
        self.assertNotEqual(pos_high["scroll_block"], "center")
        self.assertLess(pos_high["scroll_delta"], 0.0)

        # Trigger off-screen below viewport (y=780.0) -> block='end' and positive scroll_delta
        pos_below = ds.evaluate_trigger_position_for_upward_popover(
            {"x": 401.0, "y": 780.0, "width": 72.0, "height": 46.0, "top": 780.0, "bottom": 826.0, "left": 401.0, "right": 473.0},
            viewport=vp,
            page_type="video",
        )
        self.assertTrue(pos_below["needs_scroll"])
        self.assertEqual(pos_below["scroll_block"], "end")
        self.assertGreater(pos_below["scroll_delta"], 0.0)

        # /note/ right action rail at y=520 -> already in viewport, no scroll
        pos_note = ds.evaluate_trigger_position_for_upward_popover(
            {"x": 851.0, "y": 520.0, "width": 36.0, "height": 64.0, "top": 520.0, "bottom": 584.0, "left": 851.0, "right": 887.0},
            viewport=vp,
            page_type="note",
        )
        self.assertFalse(pos_note["needs_scroll"])

        # Dynamic viewport scaling: on 1920x1080, upward safe top scales dynamically (810.0 = 0.75 * 1080)
        pos_1080 = ds.evaluate_trigger_position_for_upward_popover(
            {"x": 401.0, "y": 850.0, "width": 72.0, "height": 46.0, "top": 850.0, "bottom": 896.0, "left": 401.0, "right": 473.0},
            viewport={"width": 1920.0, "height": 1080.0},
            page_type="video",
        )
        self.assertEqual(pos_1080["effective_min_top"], 810.0)
        self.assertFalse(pos_1080["needs_scroll"])

    def test_select_share_trigger_video_and_note_and_popover_clipping(self):
        # /video/: skips 0x0 video-player-share, selects visible video-share-icon-container
        video_cands = [
            {
                "idx": 0, "e2e": "video-player-share", "in_detail_video_info": False, "in_note_detail": False,
                "display": "block", "visibility": "visible", "opacity": "1", "pointer_events": "auto",
                "rect": {"x": 0, "y": 0, "width": 0, "height": 0, "top": 0, "bottom": 0, "left": 0, "right": 0},
            },
            {
                "idx": 1, "e2e": "video-share-icon-container", "in_detail_video_info": True, "in_note_detail": False,
                "display": "flex", "visibility": "visible", "opacity": "1", "pointer_events": "auto",
                "rect": {"x": 401, "y": 637, "width": 72, "height": 46, "top": 637, "bottom": 683, "left": 401, "right": 473},
                "svg_rect": {"x": 401, "y": 637, "width": 42, "height": 42, "top": 637, "bottom": 679, "left": 401, "right": 443},
            },
        ]
        sel_v = ds.select_share_trigger(video_cands, page_type="video", expected_aweme_id="7000000000000000001")
        self.assertTrue(sel_v["found"])
        self.assertEqual(sel_v["e2e"], "video-share-icon-container")
        self.assertEqual(sel_v["hover_point"], {"x": 422.0, "y": 658.0})

        # /note/: prefers visible video-player-share
        note_cands = [
            {
                "idx": 0, "e2e": "video-player-share", "in_detail_video_info": False, "in_note_detail": True,
                "display": "block", "visibility": "visible", "opacity": "1", "pointer_events": "auto",
                "rect": {"x": 851, "y": 540, "width": 36, "height": 74, "top": 540, "bottom": 614, "left": 851, "right": 887},
            },
        ]
        sel_n = ds.select_share_trigger(note_cands, page_type="note", expected_aweme_id="7000000000000000002")
        self.assertTrue(sel_n["found"])
        self.assertEqual(sel_n["e2e"], "video-player-share")

        # Popover clipping check
        clip_ok = ds.check_popover_clipping({"x": 380, "y": 160, "width": 300, "height": 468, "top": 160, "bottom": 628, "left": 380, "right": 680})
        self.assertTrue(clip_ok["ok"])
        clip_bad = ds.check_popover_clipping({"x": 380, "y": -95, "width": 300, "height": 468, "top": -95, "bottom": 373, "left": 380, "right": 680})
        self.assertFalse(clip_bad["ok"])
        self.assertTrue(clip_bad["clipped_top"])
        self.assertEqual(clip_bad["top_overflow_px"], 95.0)
        clip_zero = ds.check_popover_clipping({"x": 0, "y": 0, "width": 0, "height": 0, "top": 0, "bottom": 0, "left": 0, "right": 0})
        self.assertFalse(clip_zero["ok"])


# ---------------------------------------------------------------------------
# 3. XHR URL Matching, Network Capture, Outcome Classification
# ---------------------------------------------------------------------------

class TestNetworkAndOutcomeClassification(unittest.TestCase):
    def test_is_share_send_xhr_url(self):
        # Should match real send endpoints
        for u in (
            "https://www.douyin.com/aweme/v1/web/im/message/send/?device_platform=webapp",
            "https://imapi.snssdk.com/v1/message/send",
            "https://im-api.snssdk.com/im_api/send_message",
            "https://www.douyin.com/aweme/v1/web/share/aweme/",
            "https://www.douyin.com/share/to_friend",
        ):
            self.assertTrue(ds.is_share_send_xhr_url(u), msg=f"Should match {u}")

        # Must NOT match passive hover/relation/shorten/static asset URLs
        for u in (
            "https://www.douyin.com/aweme/v1/web/im/spotlight/relation/?count=20",
            "https://www.douyin.com/aweme/v1/web/web_shorten/?target=https://www.douyin.com/video/1",
            "https://www.douyin.com/aweme/v1/web/fancy/qrcode/info/",
            "https://lf-douyin-pc-web.douyinstatic.com/obj/share/ImShare.abc123.js",
            "https://lf-douyin-pc-web.douyinstatic.com/obj/share/ShareContent.abc123.css",
        ):
            self.assertFalse(ds.is_share_send_xhr_url(u), msg=f"Should NOT match {u}")

    def test_share_network_capture_spotlight_shorten_and_send(self):
        cdp = FakeShareCDP(
            response_bodies={
                "r_spot": {"body": json.dumps({"status_code": 0, "followings": [{"nickname": "测试好友"}]}), "base64Encoded": False},
                "r_short": {"body": json.dumps({"code": 0, "data": "https://v.douyin.com/mock123/"}), "base64Encoded": False},
                "r_send": {"body": json.dumps({"status_code": 0, "server_message_id": "7000000000000001111"}), "base64Encoded": False},
            }
        )
        net = ds.ShareNetworkCapture()
        cdp.events = [
            # Preflight OPTIONS must be ignored
            {"method": "Network.requestWillBeSent", "params": {"requestId": "r_opt", "type": "Preflight", "request": {"method": "OPTIONS", "url": "https://www.douyin.com/aweme/v1/web/im/message/send/"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "r_spot", "type": "XHR", "response": {"url": "https://www.douyin.com/aweme/v1/web/im/spotlight/relation/", "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r_spot"}},
            {"method": "Network.responseReceived", "params": {"requestId": "r_short", "type": "XHR", "response": {"url": "https://www.douyin.com/aweme/v1/web/web_shorten/", "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r_short"}},
            {"method": "Network.requestWillBeSent", "params": {"requestId": "r_send", "type": "Fetch", "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/im/message/send/"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "r_send", "type": "Fetch", "response": {"url": "https://www.douyin.com/aweme/v1/web/im/message/send/", "status": 200, "headers": {"Content-Type": "application/json"}}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r_send"}},
        ]
        net.collect(cdp)
        self.assertEqual(len(net.spotlight_relations), 1)
        self.assertEqual(net.shorten_links, ["https://v.douyin.com/mock123/"])
        self.assertEqual(len(net.send_requests), 1)
        best = net.pick_best_send_response()
        self.assertIsNotNone(best)
        self.assertEqual(best["effective_status_code"], 0)
        self.assertEqual(best["msg_id"], "7000000000000001111")

    def test_classify_share_outcome_full_matrix(self):
        # 1. Dual verified: XHR status_code=0 + DOM flip + positive toast
        ok_xhr = ds.parse_share_send_payload({"status_code": 0, "server_message_id": "7000000000000002222"}, 200)
        r1 = ds.classify_share_outcome(ok_xhr, [], dom_flipped=True, toast_text="已分享")
        self.assertTrue(r1["ok"] and r1["dual_verified"] and r1["xhr_confirmed"] and r1["dom_flipped"] and r1["toast_confirmed"])
        self.assertEqual((r1["ledger_status"], r1["exit_code"]), (da.STATUS_CONFIRMED, ds.EXIT_OK))
        self.assertEqual(r1["msg_id"], "7000000000000002222")

        # 2. XHR rate-limit rejection (3009008) -> FAILED_DEFINITE + rate_limited + translated
        rl_xhr = ds.parse_share_send_payload({"status_code": 3009008, "status_msg": "操作过于频繁"}, 200)
        r2 = ds.classify_share_outcome(rl_xhr, [], dom_flipped=False, toast_text="操作太快啦")
        self.assertFalse(r2["ok"])
        self.assertTrue(r2["rate_limited"])
        self.assertEqual(r2["error_category"], "rate_limited")
        self.assertEqual((r2["ledger_status"], r2["exit_code"]), (da.STATUS_FAILED_DEFINITE, ds.EXIT_FAILED_DEFINITE))

        # 3. XHR auth error (code 8) -> exit 3 + pause_for_human
        auth_xhr = ds.parse_share_send_payload({"status_code": 8, "status_msg": "未登录"}, 200)
        r3 = ds.classify_share_outcome(auth_xhr, [], dom_flipped=False)
        self.assertTrue(r3["pause_for_human"])
        self.assertEqual((r3["ledger_status"], r3["exit_code"]), (da.STATUS_FAILED_DEFINITE, ds.EXIT_CAPTCHA_OR_AUTH))

        # 4. Binary protobuf HTTP 200 + DOM flip -> CONFIRMED dual verified
        pb_xhr = ds.parse_share_send_payload(None, 200, raw_body_len=48, content_type="application/x-protobuf")
        r4 = ds.classify_share_outcome(pb_xhr, [], dom_flipped=True, toast_text="")
        self.assertTrue(r4["ok"] and r4["xhr_confirmed"] and r4["dual_verified"])
        self.assertEqual(r4["ledger_status"], da.STATUS_CONFIRMED)

        # 5. No HTTP XHR (e.g. Frontier WebSocket) + DOM flip + positive toast -> CONFIRMED
        r5 = ds.classify_share_outcome(None, [], dom_flipped=True, toast_text="发送成功")
        self.assertTrue(r5["ok"] and r5["dual_verified"])
        self.assertEqual((r5["ledger_status"], r5["exit_code"]), (da.STATUS_CONFIRMED, ds.EXIT_OK))

        # 6. Negative error toast without XHR -> FAILED_DEFINITE
        r6 = ds.classify_share_outcome(None, [], dom_flipped=False, toast_text="由于对方隐私设置，无法分享")
        self.assertFalse(r6["ok"])
        self.assertEqual(r6["error_category"], "blocked_by_user")
        self.assertEqual((r6["ledger_status"], r6["exit_code"]), (da.STATUS_FAILED_DEFINITE, ds.EXIT_FAILED_DEFINITE))

        # 7. Network failure + optimistic DOM flip -> UNKNOWN_NEED_AUDIT (exit 6)
        r7 = ds.classify_share_outcome(
            None, [{"request_id": "r1", "error_text": "net::ERR_CONNECTION_RESET"}], dom_flipped=True
        )
        self.assertEqual((r7["ledger_status"], r7["exit_code"]), (da.STATUS_UNKNOWN_NEED_AUDIT, ds.EXIT_UNKNOWN_AUDIT))

        # 8. Completely uncertain (no XHR, no DOM flip, no toast) -> UNKNOWN_NEED_AUDIT (exit 6)
        r8 = ds.classify_share_outcome(None, [], dom_flipped=False, toast_text="")
        self.assertEqual((r8["ledger_status"], r8["exit_code"]), (da.STATUS_UNKNOWN_NEED_AUDIT, ds.EXIT_UNKNOWN_AUDIT))

        # 9. Empty HTTP 200 -> UNKNOWN_NEED_AUDIT (never blindly confirms)
        empty_xhr = ds.parse_share_send_payload(None, 200, raw_body_len=0)
        r9 = ds.classify_share_outcome(empty_xhr, [], dom_flipped=True, toast_text="")
        self.assertEqual((r9["ledger_status"], r9["exit_code"]), (da.STATUS_UNKNOWN_NEED_AUDIT, ds.EXIT_UNKNOWN_AUDIT))

        # 10. Post-click captcha -> exit 3 + pause_for_human
        r10 = ds.classify_share_outcome(None, [], dom_flipped=False, post_captcha=True)
        self.assertTrue(r10["pause_for_human"])
        self.assertEqual(r10["exit_code"], ds.EXIT_CAPTCHA_OR_AUTH)


# ---------------------------------------------------------------------------
# 4. All 5 Safety Gates, 5-State Ledger, Dry-Run Guarantee, Live Send Workflow
# ---------------------------------------------------------------------------

class TestShareGatesLedgerAndWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.db_path = self.td / "state.db"
        self.env_path = self.td / "send.env"
        _init_temp_state_db(self.db_path, allowed_chats=["测试好友"])
        _write_send_env(self.env_path, allow_send=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_gate1_send_env_disabled_blocks_send_exit_5_zero_browser(self):
        _write_send_env(self.env_path, allow_send=False)
        args = _make_args(target_pos="7000000000000000001", to="测试好友", send=True, task_id="t_env", no_lock=True)
        with mock.patch.object(ds, "get_work_tab", side_effect=AssertionError("must not touch browser")):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code, ds.EXIT_BLOCKED_GATE)
        self.assertEqual(res["error"], "blocked_by_send_env")
        self.assertFalse(res["sent"])

    def test_gate2_whitelist_blocks_unlisted_recipient_exit_5_zero_browser(self):
        args = _make_args(target_pos="7000000000000000001", to="未授权陌生人", send=True, task_id="t_wl", no_lock=True)
        with mock.patch.object(ds, "get_work_tab", side_effect=AssertionError("must not touch browser")):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code, ds.EXIT_BLOCKED_GATE)
        self.assertEqual(res["error"], "blocked_by_whitelist")
        self.assertIn("chat_not_in_whitelist:未授权陌生人", res["blocked_by"])

    def test_gate3_cooldown_blocks_send_exit_5_zero_browser(self):
        cdpmod.record_rate_limit_cooldown("share:test_rl", db_path=self.db_path)
        args = _make_args(target_pos="7000000000000000001", to="测试好友", send=True, task_id="t_cd", no_lock=True)
        with mock.patch.object(ds, "get_work_tab", side_effect=AssertionError("must not touch browser")):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code, ds.EXIT_BLOCKED_GATE)
        self.assertEqual(res["error"], "rate_limit_cooldown_active")

    def test_gate3_write_fuse_blocks_send_exit_5_zero_browser(self):
        _write_send_env(self.env_path, allow_send=True, extra="SEESTARS_FUSE_SHARE_24H=2")
        cdpmod.record_write_fuse_event("share", target_key="7000000000000000010:测试好友", db_path=self.db_path)
        cdpmod.record_write_fuse_event("share", target_key="7000000000000000011:测试好友", db_path=self.db_path)
        args = _make_args(target_pos="7000000000000000001", to="测试好友", send=True, task_id="t_fuse", no_lock=True)
        with mock.patch.object(ds, "get_work_tab", side_effect=AssertionError("must not touch browser")):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code, ds.EXIT_BLOCKED_GATE)
        self.assertEqual(res["error"], "write_fuse_tripped")

    def test_gate3_account_fingerprint_mismatch_blocks_send_exit_5_zero_clicks(self):
        cdpmod.bind_account_fingerprint("bound_uid_aaaaaaaaaaaaaaaaaaaa", db_path=self.db_path, source="cookie:uid_tt")
        fake_cdp = FakeShareCDP(account_cookie_uid="other_uid_bbbbbbbbbbbbbbbbbbbb")
        args = _make_args(target_pos="7000000000000000001", to="测试好友", send=True, task_id="t_acct", no_lock=True)
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch.object(ds, "open_share_popover_via_hover", side_effect=AssertionError("must not hover when account mismatched")),
        ):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code, ds.EXIT_BLOCKED_GATE)
        self.assertEqual(res["error"], "account_mismatch")
        self.assertEqual(fake_cdp.human_clicks, [])

    def test_gate4_ledger_5_state_prechecks_confirmed_sending_unknown_failed(self):
        aid = "7000000000000000001"
        lkey = ds.resolve_share_ledger_key(aid, "测试好友")
        self.assertEqual(lkey, "7000000000000000001:测试好友")

        # CONFIRMED -> skip exit 0
        da.mark("t_conf", lkey, "share", da.STATUS_CONFIRMED, detail="done", db_path=self.db_path)
        args_c = _make_args(target_pos=aid, to="测试好友", send=True, task_id="t_conf", no_lock=True)
        with mock.patch.object(ds, "get_work_tab", side_effect=AssertionError("must not touch browser")):
            res_c, code_c = ds.run_share(args_c, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_c, ds.EXIT_OK)
        self.assertTrue(res_c["already_confirmed"])
        self.assertFalse(res_c["sent"])

        # SENDING -> blocked exit 5 without --audit-retry
        da.claim("t_send", lkey, "share", detail="mid", db_path=self.db_path)
        args_s = _make_args(target_pos=aid, to="测试好友", send=True, task_id="t_send", no_lock=True)
        with mock.patch.object(ds, "get_work_tab", side_effect=AssertionError("must not touch browser")):
            res_s, code_s = ds.run_share(args_s, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_s, ds.EXIT_BLOCKED_GATE)
        self.assertEqual(res_s["error"], "blocked_by_ledger_state")

        # UNKNOWN_NEED_AUDIT -> blocked exit 5 without --audit-retry
        da.claim("t_unk", lkey, "share", detail="try1", db_path=self.db_path)
        da.mark("t_unk", lkey, "share", da.STATUS_UNKNOWN_NEED_AUDIT, detail="timeout", db_path=self.db_path)
        args_u = _make_args(target_pos=aid, to="测试好友", send=True, task_id="t_unk", no_lock=True)
        with mock.patch.object(ds, "get_work_tab", side_effect=AssertionError("must not touch browser")):
            res_u, code_u = ds.run_share(args_u, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_u, ds.EXIT_BLOCKED_GATE)

        # FAILED_DEFINITE at max_attempts (2/2) -> blocked exit 5
        da.claim("t_max", lkey, "share", detail="try1", max_attempts=2, db_path=self.db_path)
        da.mark("t_max", lkey, "share", da.STATUS_FAILED_DEFINITE, detail="err1", db_path=self.db_path)
        da.claim("t_max", lkey, "share", detail="try2", max_attempts=2, db_path=self.db_path)
        da.mark("t_max", lkey, "share", da.STATUS_FAILED_DEFINITE, detail="err2", db_path=self.db_path)
        args_m = _make_args(target_pos=aid, to="测试好友", send=True, task_id="t_max", max_attempts=2, no_lock=True)
        with mock.patch.object(ds, "get_work_tab", side_effect=AssertionError("must not touch browser")):
            res_m, code_m = ds.run_share(args_m, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_m, ds.EXIT_BLOCKED_GATE)

    def test_dry_run_never_blocked_by_gates_zero_clicks_closes_popover_and_parks(self):
        # Even when send.env=0, recipient NOT whitelisted, cooldown active, and fuse tripped:
        # dry-run MUST still succeed with exit 0, ZERO send clicks, and clean popover close!
        _write_send_env(self.env_path, allow_send=False, extra="SEESTARS_FUSE_SHARE_24H=1")
        cdpmod.record_rate_limit_cooldown("share:test", db_path=self.db_path)
        cdpmod.record_write_fuse_event("share", target_key="7000000000000000099:x", db_path=self.db_path)

        fake_cdp = FakeShareCDP()
        shot_path = self.td / "share-dryrun.jpg"
        rows = [_sample_row(0, "非白名单好友"), _sample_row(1, "其他好友")]

        args = _make_args(
            target_pos="7000000000000000001",
            to="非白名单好友",
            note="附言测试",
            screenshot=str(shot_path),
            no_lock=True,
        )
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": ["media_dom_pause"], "after": {"all_media_paused": True}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open(rows, has_note_input=False)),
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=_sample_btn_loc()),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}) as m_park,
        ):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)

        self.assertEqual(code, ds.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["sent"])
        self.assertFalse(res["clicked"])
        self.assertEqual(fake_cdp.human_clicks, [])  # ZERO clicks!
        self.assertIn("Escape", fake_cdp.keys)       # Popover closed with Escape + mouseMoved(10, 10)
        self.assertIn((10.0, 10.0), fake_cdp.mouse_moves)
        self.assertTrue(res["popover"]["closed"])
        self.assertTrue(res["popover_closed"])
        self.assertTrue(shot_path.exists())
        self.assertFalse(res["note_applied"])
        self.assertEqual(res["note_via"], "chat_followup")
        self.assertEqual(res["note_reason"], "dry_run_would_send_via_chat_followup")
        self.assertIsNone(da.get_action("dry", "7000000000000000001:非白名单好友", "share", db_path=self.db_path))
        m_park.assert_called_once()
        self.assertTrue(fake_cdp.closed)

    def test_live_send_confirmed_records_ledger_fuse_and_resets_cooldown_streak(self):
        # Seed an expired cooldown streak (streak=2, until=0) to confirm reset_cooldown_streak_on_success runs
        cdpmod.db_set_state("cooldown_streak", "2", db_path=self.db_path)
        cdpmod.db_set_state("cooldown_until_epoch", "0", db_path=self.db_path)
        cdpmod.bind_account_fingerprint("a1b2c3d4e5f60718293a4b5c6d7e8f90", db_path=self.db_path, source="cookie:uid_tt")

        send_events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "req1", "type": "Fetch", "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/im/message/send/"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "req1", "type": "Fetch", "response": {"url": "https://www.douyin.com/aweme/v1/web/im/message/send/", "status": 200, "headers": {"Content-Type": "application/json"}}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "req1"}},
        ]
        fake_cdp = FakeShareCDP(
            send_events_on_click=send_events,
            response_bodies={"req1": {"body": json.dumps({"status_code": 0, "server_message_id": "7000000000000008888"}), "base64Encoded": False}},
        )
        rows = [_sample_row(0, "测试好友")]
        args = _make_args(
            target_pos="7000000000000000001",
            to="测试好友",
            note="看看这个",
            send=True,
            task_id="task_live_1",
            screenshot="none",
            no_lock=True,
        )
        call_order: List[str] = []

        def _park_side_effect(*_a, **_kw):
            call_order.append("park_work")
            return {"parked": True, "chat_refocused": True}

        def _note_followup_side_effect(**kwargs):
            call_order.append("chat_followup")
            self.assertTrue(fake_cdp.closed)  # work CDP MUST close before chat Tab opens!
            self.assertEqual(kwargs["chat_name"], "测试好友")
            self.assertEqual(kwargs["note_text"], "看看这个")
            self.assertEqual(kwargs["aweme_id"], "7000000000000000001")
            self.assertEqual(kwargs["task_id"], "task_live_1")
            return {
                "ok": True,
                "sent": True,
                "verified": True,
                "note_applied": True,
                "note_via": "chat_followup",
                "note_reason": "sent_via_chat_followup",
                "ledger_status": da.STATUS_CONFIRMED,
            }

        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open(rows)),
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=_sample_btn_loc()),
            mock.patch.object(ds, "maybe_handle_secondary_share_modal", return_value={"modal_found": False, "note_applied": False, "note_reason": "popover_has_no_note_input", "confirm_clicked": False}),
            mock.patch.object(ds, "read_share_button_post_state", return_value={"exists": True, "flipped": True, "button_text": "捎句话", "disabled": False}),
            mock.patch.object(safety_rt, "capture_visible_toast", return_value="分享成功"),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", side_effect=_park_side_effect) as m_park,
            mock.patch.object(ds, "send_share_note_via_chat_tab", side_effect=_note_followup_side_effect) as m_note,
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)

        self.assertEqual(code, ds.EXIT_OK)
        self.assertTrue(res["ok"] and res["sent"] and res["dual_verified"])
        self.assertEqual(res["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(res["msg_id"], "7000000000000008888")
        self.assertTrue(res["note_applied"])
        self.assertEqual(res["note_via"], "chat_followup")
        self.assertEqual(res["note_reason"], "sent_via_chat_followup")
        self.assertEqual(call_order, ["park_work", "chat_followup"])
        m_park.assert_called_once()
        m_note.assert_called_once()
        self.assertEqual(len(fake_cdp.human_clicks), 1)
        self.assertIn("Escape", fake_cdp.keys)
        self.assertIn((10.0, 10.0), fake_cdp.mouse_moves)

        # Verify SQLite ledger, write_fuse_log, and cooldown streak reset!
        row = da.get_action("task_live_1", "7000000000000000001:测试好友", "share", db_path=self.db_path)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], da.STATUS_CONFIRMED)
        self.assertEqual(row["cid"], "7000000000000008888")
        fuse = cdpmod.check_write_fuse("share", db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(fuse["count"], 1)
        self.assertEqual(cdpmod.check_write_cooldown(db_path=self.db_path)["streak"], 0)

    def test_live_send_audit_retry_releases_unknown_and_confirms(self):
        lkey = "7000000000000000001:测试好友"
        da.claim("task_audit", lkey, "share", detail="try1", max_attempts=2, db_path=self.db_path)
        da.mark("task_audit", lkey, "share", da.STATUS_UNKNOWN_NEED_AUDIT, detail="prev_timeout", db_path=self.db_path)

        send_events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "req2", "type": "Fetch", "request": {"method": "POST", "url": "https://imapi.snssdk.com/v1/message/send"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "req2", "type": "Fetch", "response": {"url": "https://imapi.snssdk.com/v1/message/send", "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "req2"}},
        ]
        fake_cdp = FakeShareCDP(
            send_events_on_click=send_events,
            response_bodies={"req2": {"body": json.dumps({"status_code": 0}), "base64Encoded": False}},
        )
        rows = [_sample_row(0, "测试好友")]
        args = _make_args(
            target_pos="7000000000000000001",
            to="测试好友",
            send=True,
            audit_retry=True,
            task_id="task_audit",
            max_attempts=2,
            screenshot="none",
            no_lock=True,
        )
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open(rows)),
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=_sample_btn_loc()),
            mock.patch.object(ds, "maybe_handle_secondary_share_modal", return_value={"modal_found": False, "note_applied": False, "note_reason": "no_note_provided", "confirm_clicked": False}),
            mock.patch.object(ds, "read_share_button_post_state", return_value={"exists": True, "flipped": True, "button_text": "已分享", "disabled": True}),
            mock.patch.object(safety_rt, "capture_visible_toast", return_value=""),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)

        self.assertEqual(code, ds.EXIT_OK)
        self.assertEqual(res["ledger_status"], da.STATUS_CONFIRMED)
        row = da.get_action("task_audit", lkey, "share", db_path=self.db_path)
        self.assertEqual(row["attempt_count"], 2)
        self.assertEqual(row["status"], da.STATUS_CONFIRMED)

    def test_live_send_rate_limit_records_cooldown_and_uncertain_marks_unknown(self):
        # Part A: Rate limited XHR -> FAILED_DEFINITE (exit 4) + record_rate_limit_cooldown + NO fuse write
        rl_events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "r_rl", "type": "Fetch", "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/im/message/send/"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "r_rl", "type": "Fetch", "response": {"url": "https://www.douyin.com/aweme/v1/web/im/message/send/", "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r_rl"}},
        ]
        fake_cdp = FakeShareCDP(
            send_events_on_click=rl_events,
            response_bodies={"r_rl": {"body": json.dumps({"status_code": 3009008, "status_msg": "操作过于频繁"}), "base64Encoded": False}},
        )
        rows = [_sample_row(0, "测试好友")]
        args = _make_args(target_pos="7000000000000000001", to="测试好友", send=True, task_id="task_rl", screenshot="none", no_lock=True)
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open(rows)),
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=_sample_btn_loc()),
            mock.patch.object(ds, "maybe_handle_secondary_share_modal", return_value={"modal_found": False, "note_applied": False, "note_reason": "no_note_provided", "confirm_clicked": False}),
            mock.patch.object(ds, "read_share_button_post_state", return_value={"exists": True, "flipped": False, "button_text": "分享", "disabled": False}),
            mock.patch.object(safety_rt, "capture_visible_toast", return_value="操作过于频繁"),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)

        self.assertEqual(code, ds.EXIT_FAILED_DEFINITE)
        self.assertTrue(res["rate_limited"])
        self.assertEqual(res["error_category"], "rate_limited")
        self.assertEqual(res["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertTrue(cdpmod.check_write_cooldown(db_path=self.db_path)["active"])
        self.assertEqual(cdpmod.check_write_fuse("share", db_path=self.db_path, send_env_file=self.env_path)["count"], 0)

        # Part B: Clear cooldown & simulate uncertain outcome -> UNKNOWN_NEED_AUDIT (exit 6)
        cdpmod.clear_rate_limit_cooldown(db_path=self.db_path)
        fake_cdp_u = FakeShareCDP()
        args_u = _make_args(target_pos="7000000000000000002", to="测试好友", send=True, task_id="task_unk2", screenshot="none", timeout=2.0, no_lock=True)
        # Fast-forward time inside wait loop by capping wait_dl cleanly
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp_u),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000002"}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open(rows)),
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=_sample_btn_loc()),
            mock.patch.object(ds, "maybe_handle_secondary_share_modal", return_value={"modal_found": False, "note_applied": False, "note_reason": "no_note_provided", "confirm_clicked": False}),
            mock.patch.object(ds, "read_share_button_post_state", return_value={"exists": True, "flipped": False, "button_text": "分享", "disabled": False}),
            mock.patch.object(safety_rt, "capture_visible_toast", return_value=""),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch.object(ds.dc.ActionBudget, "cap_timeout", return_value=0.01),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res_u, code_u = ds.run_share(args_u, db_path=self.db_path, send_env_file=self.env_path)

        self.assertEqual(code_u, ds.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(res_u["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        row_u = da.get_action("task_unk2", "7000000000000000002:测试好友", "share", db_path=self.db_path)
        self.assertEqual(row_u["status"], da.STATUS_UNKNOWN_NEED_AUDIT)

    def test_dom_failure_attaches_capture_failure_diag_and_exits_4(self):
        fake_cdp = FakeShareCDP()
        rows_initial = [_sample_row(0, "路人甲")]
        args = _make_args(target_pos="7000000000000000001", to="测试好友", screenshot="none", no_lock=True)
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open(rows_initial)),
            mock.patch.object(ds, "search_recipient_in_popover", return_value={
                "ok": True,
                "snapshot": _sample_popover_open([])["snapshot"],
                "match": {"found": False, "ambiguous": False, "reason": "recipient_not_found", "candidates": []},
            }),
            mock.patch.object(diag_rt, "capture_failure_diag", return_value={"diag_screenshot": "/tmp/diag_recipient_not_found.jpg", "diag_bytes": 1234, "diag_hint": {}}) as m_diag,
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)

        self.assertEqual(code, ds.EXIT_FAILED_DEFINITE)
        self.assertEqual(res["error"], "recipient_not_found")
        self.assertEqual(res["found_via"], "search")
        self.assertEqual(res.get("diag_screenshot"), "/tmp/diag_recipient_not_found.jpg")
        self.assertTrue(res.get("popover_closed"))
        m_diag.assert_called_once()

    def test_close_share_popover_focused_search_fallback_neutral_click(self):
        # 1. When Escape + mouseMoved(10, 10) succeeds directly, neutral click is NOT used
        cdp_direct = FakeShareCDP()
        with (
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            info_direct = ds.close_share_popover(cdp_direct, timeout=0.6)
        self.assertTrue(info_direct["closed"])
        self.assertFalse(info_direct["used_neutral_click_fallback"])
        self.assertEqual(cdp_direct.click_points, [])

        # 2. When search <input> holds focus, Escape + mouseMoved(10, 10) leaves popover open;
        #    close_share_popover MUST blur activeElement + click_point(10, 10) + mouseMoved(10, 10)
        cdp_focused = FakeShareCDP()

        def _popover_open_until_neutral_click(_cdp) -> bool:
            return (10.0, 10.0) not in cdp_focused.click_points

        fake_clock = [0.0]

        def _fake_time() -> float:
            fake_clock[0] += 0.25
            return fake_clock[0]

        with (
            mock.patch.object(ds, "is_share_popover_open", side_effect=_popover_open_until_neutral_click),
            mock.patch("douyin_share.time.time", side_effect=_fake_time),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            info_fb = ds.close_share_popover(cdp_focused, timeout=1.0)

        self.assertTrue(info_fb["closed"])
        self.assertFalse(info_fb["still_open"])
        self.assertTrue(info_fb["used_neutral_click_fallback"])
        self.assertIn("Escape", cdp_focused.keys)
        self.assertEqual(cdp_focused.click_points, [(10.0, 10.0)])
        self.assertGreaterEqual(cdp_focused.mouse_moves.count((10.0, 10.0)), 2)
        self.assertTrue(any("activeElement.blur" in expr for expr in cdp_focused.eval_exprs))

        # 3. End-to-end exit-4 recipient_not_found with --no-park still dismisses search-focused popover
        #    via neutral click fallback in finally and reports top-level popover_closed=True!
        cdp_fail = FakeShareCDP()

        def _fail_popover_open(_cdp) -> bool:
            return (10.0, 10.0) not in cdp_fail.click_points

        args_fail = _make_args(
            target_pos="7000000000000000001",
            to="不存在的测试对象_XYZ_999",
            screenshot="none",
            no_park=True,
            no_lock=True,
        )
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=cdp_fail),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": cdp_fail.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open([_sample_row(0, "路人甲")])),
            mock.patch.object(ds, "search_recipient_in_popover", return_value={
                "ok": True,
                "snapshot": _sample_popover_open([])["snapshot"],
                "match": {"found": False, "ambiguous": False, "reason": "recipient_not_found", "candidates": []},
            }),
            mock.patch.object(diag_rt, "capture_failure_diag", return_value={"diag_screenshot": "/tmp/diag_nf.jpg", "diag_bytes": 12000, "diag_hint": {}}),
            mock.patch.object(ds, "is_share_popover_open", side_effect=_fail_popover_open),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res_fail, code_fail = ds.run_share(args_fail, db_path=self.db_path, send_env_file=self.env_path)

        self.assertEqual(code_fail, ds.EXIT_FAILED_DEFINITE)
        self.assertEqual(res_fail["error"], "recipient_not_found")
        self.assertTrue(res_fail["popover_closed"])
        self.assertEqual(cdp_fail.click_points, [(10.0, 10.0)])
        self.assertTrue(res_fail["park"]["skipped"])

    def test_fsm_paused_and_captcha_and_url_drift_guards(self):
        # FSM PAUSED_FOR_HUMAN blocks --send with exit 3 before browser
        cdpmod.db_set_state("fsm_state", "PAUSED_FOR_HUMAN", db_path=self.db_path)
        args_p = _make_args(target_pos="7000000000000000001", to="测试好友", send=True, task_id="t_fsm", no_lock=True)
        with mock.patch.object(ds, "get_work_tab", side_effect=AssertionError("must not touch browser")):
            res_p, code_p = ds.run_share(args_p, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_p, ds.EXIT_CAPTCHA_OR_AUTH)
        self.assertEqual(res_p["error"], "fsm_paused_for_human")

        # Restore IDLE; simulate captcha on work tab -> writes PAUSED_FOR_HUMAN + exit 3
        cdpmod.db_set_state("fsm_state", "IDLE", db_path=self.db_path)
        fake_cdp = FakeShareCDP()
        args_cap = _make_args(target_pos="7000000000000000001", to="测试好友", screenshot="none", no_lock=True)
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": True, "login_expired": False, "unavailable": False, "url": fake_cdp.url}),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res_cap, code_cap = ds.run_share(args_cap, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_cap, ds.EXIT_CAPTCHA_OR_AUTH)
        self.assertEqual(res_cap["error"], "captcha_detected")
        self.assertEqual(cdpmod.db_get_state("fsm_state", "", db_path=self.db_path), "PAUSED_FOR_HUMAN")

        # URL drift aborts with exit 4
        cdpmod.db_set_state("fsm_state", "IDLE", db_path=self.db_path)
        fake_cdp_drift = FakeShareCDP(url="https://www.douyin.com/video/7000000000000009999")
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp_drift),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp_drift.url}),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res_d, code_d = ds.run_share(args_cap, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_d, ds.EXIT_FAILED_DEFINITE)
        self.assertEqual(res_d["error"], "url_aweme_id_drifted")
        self.assertTrue(res_d["drifted"])

    def test_short_url_post_redirect_ledger_skip_and_recipient_isolation(self):
        # Short URL resolves to 7000000000000000009; pre-seed CONFIRMED for 测试好友
        da.mark("t_short", "7000000000000000009:测试好友", "share", da.STATUS_CONFIRMED, detail="already", db_path=self.db_path)
        fake_cdp = FakeShareCDP(url="https://www.douyin.com/video/7000000000000000009")
        args = _make_args(target_pos="https://v.douyin.com/mockShort/", to="测试好友", send=True, task_id="t_short", no_lock=True)
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch.object(ds, "open_share_popover_via_hover", side_effect=AssertionError("must skip before hover")),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code, ds.EXIT_OK)
        self.assertTrue(res["already_confirmed"])
        self.assertEqual(res["aweme_id"], "7000000000000000009")

        # Distinct recipient key does NOT collide with confirmed key on same aweme_id
        self.assertNotEqual(
            ds.resolve_share_ledger_key("7000000000000000009", "测试好友"),
            ds.resolve_share_ledger_key("7000000000000000009", "其他好友"),
        )

    def test_search_fallback_triggered_when_initial_rows_have_only_partial_siblings_and_no_park(self):
        fake_cdp = FakeShareCDP()
        initial_rows = [_sample_row(0, "测试好友A"), _sample_row(1, "测试好友B")]
        searched_rows = [_sample_row(0, "测试好友"), _sample_row(1, "测试好友A")]
        args = _make_args(target_pos="7000000000000000001", to="测试好友", screenshot="none", no_park=True, no_lock=True)
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open(initial_rows)),
            mock.patch.object(ds, "search_recipient_in_popover", return_value={
                "ok": True,
                "snapshot": _sample_popover_open(searched_rows)["snapshot"],
                "match": ds.select_share_recipient_candidate(searched_rows, "测试好友"),
            }) as m_search,
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=_sample_btn_loc()),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", side_effect=AssertionError("must not park when --no-park")),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code, ds.EXIT_OK)
        m_search.assert_called_once()
        self.assertEqual(res["recipient"]["found_via"], "search")
        self.assertTrue(res["popover"]["closed"])
        self.assertTrue(res["park"]["skipped"])

    def test_failed_definite_retry_and_secondary_modal_note_handling(self):
        # FAILED_DEFINITE at attempt 1 retries cleanly on attempt 2 and reaches CONFIRMED
        lkey = "7000000000000000001:测试好友"
        da.claim("t_retry", lkey, "share", detail="try1", max_attempts=2, db_path=self.db_path)
        da.mark("t_retry", lkey, "share", da.STATUS_FAILED_DEFINITE, detail="err1", db_path=self.db_path)

        send_events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "req_r2", "type": "Fetch", "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/im/message/send/"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "req_r2", "type": "Fetch", "response": {"url": "https://www.douyin.com/aweme/v1/web/im/message/send/", "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "req_r2"}},
        ]
        fake_cdp_r = FakeShareCDP(
            send_events_on_click=send_events,
            response_bodies={"req_r2": {"body": json.dumps({"status_code": 0}), "base64Encoded": False}},
        )
        args_r = _make_args(target_pos="7000000000000000001", to="测试好友", send=True, task_id="t_retry", max_attempts=2, screenshot="none", no_lock=True)
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp_r),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp_r.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open([_sample_row(0, "测试好友")])),
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=_sample_btn_loc()),
            mock.patch.object(ds, "maybe_handle_secondary_share_modal", return_value={"modal_found": False, "note_applied": False, "note_reason": "no_note_provided", "confirm_clicked": False}),
            mock.patch.object(ds, "read_share_button_post_state", return_value={"exists": True, "flipped": True, "button_text": "已分享", "disabled": True}),
            mock.patch.object(safety_rt, "capture_visible_toast", return_value="已分享"),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res_r, code_r = ds.run_share(args_r, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_r, ds.EXIT_OK)
        row_r = da.get_action("t_retry", lkey, "share", db_path=self.db_path)
        self.assertEqual((row_r["status"], row_r["attempt_count"]), (da.STATUS_CONFIRMED, 2))

        fake_cdp = FakeShareCDP()
        # Secondary modal probe returns a modal WITH an explicit note input & confirm button
        with (
            mock.patch.object(fake_cdp, "eval_js", return_value={
                "modal_found": True,
                "has_note_input": True,
                "note_point": {"x": 500.0, "y": 400.0},
                "has_confirm_btn": True,
                "confirm_point": {"x": 580.0, "y": 460.0},
            }),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            modal_res = ds.maybe_handle_secondary_share_modal(fake_cdp, note="这条很棒")
        self.assertTrue(modal_res["modal_found"])
        self.assertTrue(modal_res["note_applied"])
        self.assertEqual(modal_res["note_reason"], "applied_in_share_modal")
        self.assertTrue(modal_res["confirm_clicked"])
        self.assertEqual(fake_cdp.inserted_texts, ["这条很棒"])

        # Regression guard: share modules must NEVER call scrollIntoView with block:'center'
        share_files = [BIN_DIR / "douyin_share.py"] + sorted((BIN_DIR.parent / "douyin_bot" / "features" / "share").glob("*.py"))
        for sf in share_files:
            src = sf.read_text(encoding="utf-8")
            self.assertNotIn("scrollIntoView({block: 'center'", src, msg=f"forbidden block:'center' in {sf}")
            self.assertNotIn('scrollIntoView({block: "center"', src, msg=f"forbidden block:\"center\" in {sf}")
            self.assertNotIn("scrollIntoView({ block: 'center'", src, msg=f"forbidden block:'center' in {sf}")
            self.assertNotIn('scrollIntoView({ block: "center"', src, msg=f"forbidden block:\"center\" in {sf}")

    def test_imapi_protobuf_200_shaojuhua_flip_and_floating_toast_fallback(self):
        # 1. imapi.douyin.com HTTP 200 binary protobuf sets binary_ok=True even without literal protobuf Content-Type
        pb_imapi = ds.parse_share_send_payload(
            None, 200, raw_body_len=64, raw_body_preview="\x08\x01\x12\x05hello",
            method="POST", content_type="", url="https://imapi.douyin.com/v1/message/send?aid=6383",
        )
        self.assertTrue(pb_imapi["binary_ok"])
        self.assertFalse(pb_imapi["parse_ok"])

        # HTML error page or empty 200 on imapi MUST NOT set binary_ok=True
        html_imapi = ds.parse_share_send_payload(
            None, 200, raw_body_len=200, raw_body_preview="<!DOCTYPE html><html>",
            method="POST", content_type="text/html", url="https://imapi.douyin.com/v1/message/send",
        )
        self.assertFalse(html_imapi["binary_ok"])
        empty_imapi = ds.parse_share_send_payload(
            None, 200, raw_body_len=0, raw_body_preview="",
            method="POST", content_type="application/x-protobuf", url="https://imapi.douyin.com/v1/message/send",
        )
        self.assertFalse(empty_imapi["binary_ok"])

        # 2. Live-verified Douyin Web path: imapi.douyin.com base64 protobuf HTTP 200 + button flip to '捎句话' + '分享成功' toast
        pb_b64 = base64.b64encode(b"\x08\xc8\x01\x12\x10im_share_ok_pb").decode("ascii")
        send_events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "req_pb", "type": "Fetch", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send?aid=6383"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "req_pb", "type": "Fetch", "response": {"url": "https://imapi.douyin.com/v1/message/send?aid=6383", "status": 200, "headers": {}}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "req_pb"}},
        ]
        fake_cdp = FakeShareCDP(
            send_events_on_click=send_events,
            response_bodies={"req_pb": {"body": pb_b64, "base64Encoded": True}},
        )
        btn_loc = _sample_btn_loc()
        btn_loc["data_userid"] = "100000000001"
        args = _make_args(
            target_pos="7000000000000000001",
            to="测试好友",
            send=True,
            task_id="task_pb_shaojuhua",
            screenshot="none",
            no_lock=True,
        )
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_cdp),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open([_sample_row(0, "测试好友")])),
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=btn_loc),
            mock.patch.object(ds, "maybe_handle_secondary_share_modal", side_effect=AssertionError("should not delay for modal when immediately confirmed")),
            mock.patch.object(ds, "read_share_button_post_state", return_value={"exists": True, "flipped": True, "button_text": "捎句话", "disabled": False, "has_shared_class": True, "found_via": "data_userid"}) as m_post,
            mock.patch.object(safety_rt, "capture_visible_toast", return_value=""),
            mock.patch.object(fake_cdp, "eval_js", side_effect=lambda expr, **kw: (
                "分享成功" if "toastRe" in expr else (fake_cdp.url if "location.href" in expr and len(expr) < 40 else True)
            )),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res, code = ds.run_share(args, db_path=self.db_path, send_env_file=self.env_path)

        self.assertEqual(code, ds.EXIT_OK)
        self.assertTrue(res["ok"] and res["xhr_confirmed"] and res["dom_flipped"] and res["toast_confirmed"] and res["dual_verified"])
        self.assertEqual(res["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(res["button_post_state"]["button_text"], "捎句话")
        self.assertEqual(res["toast_text"], "分享成功")
        self.assertTrue(res["send_xhr"]["binary_ok"])
        m_post.assert_called_with(fake_cdp, btn_loc["target_nonce"], data_userid="100000000001", recipient_name="测试好友")

        # 3. Verify read_share_button_post_state JS checks '捎句话', hasShared, data-userid, and structured args
        cdp_probe = FakeShareCDP()
        with mock.patch.object(cdp_probe, "call_js_fn", return_value={"exists": True, "flipped": True, "button_text": "捎句话", "disabled": False, "has_shared_class": True, "found_via": "data_userid"}) as m_call_fn:
            st = ds.read_share_button_post_state(cdp_probe, "tnonce1", data_userid="123456", recipient_name="测试好友")
        self.assertTrue(st["flipped"])
        js_expr = m_call_fn.call_args[0][0]
        call_args = m_call_fn.call_args.kwargs.get("args") or {}
        self.assertIn("捎句话", js_expr)
        self.assertIn("hasShared", js_expr)
        self.assertIn("data-userid", js_expr)
        self.assertEqual(call_args.get("data_userid"), "123456")
        self.assertEqual(call_args.get("recipient_name"), "测试好友")

        # 4. Evicted CDP response body on HTTP 200 application/x-protobuf (live group-share regression):
        #    (a) loadingFinished.encodedDataLength > 0 recovers binary_ok=True directly
        class _EvictedBodyCDP(FakeShareCDP):
            def call(self, method: str, params=None, timeout: float = 15.0):
                if method == "Network.getResponseBody":
                    raise RuntimeError("No resource with given identifier found")
                return super().call(method, params, timeout=timeout)

        cdp_ev1 = _EvictedBodyCDP()
        net_ev1 = ds.ShareNetworkCapture()
        cdp_ev1.events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "r_ev1", "type": "Fetch", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "r_ev1", "type": "Fetch", "response": {"url": "https://imapi.douyin.com/v1/message/send", "status": 200, "headers": {"Content-Type": "application/x-protobuf"}}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r_ev1", "encodedDataLength": 129}},
        ]
        net_ev1.collect(cdp_ev1)
        best_ev1 = net_ev1.pick_best_send_response()
        self.assertTrue(best_ev1["binary_ok"])
        self.assertEqual(best_ev1["raw_body_len"], 129)
        out_ev1 = ds.classify_share_outcome(best_ev1, [], dom_flipped=True, toast_text="分享成功")
        self.assertEqual((out_ev1["ledger_status"], out_ev1["exit_code"]), (da.STATUS_CONFIRMED, ds.EXIT_OK))

        #    (b) Even if encodedDataLength==0 when getResponseBody failed, body_evicted_binary confirms
        #        ONLY when BOTH dom_flipped AND positive_toast hold (genuine empty 200 stays UNKNOWN)
        cdp_ev2 = _EvictedBodyCDP()
        net_ev2 = ds.ShareNetworkCapture()
        cdp_ev2.events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "r_ev2", "type": "Fetch", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "r_ev2", "type": "Fetch", "response": {"url": "https://imapi.douyin.com/v1/message/send", "status": 200, "headers": {"Content-Type": "application/x-protobuf"}}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r_ev2", "encodedDataLength": 0}},
        ]
        net_ev2.collect(cdp_ev2)
        best_ev2 = net_ev2.pick_best_send_response()
        self.assertTrue(best_ev2["body_evicted_binary"])
        out_ev2_ok = ds.classify_share_outcome(best_ev2, [], dom_flipped=True, toast_text="分享成功")
        self.assertEqual((out_ev2_ok["ledger_status"], out_ev2_ok["exit_code"]), (da.STATUS_CONFIRMED, ds.EXIT_OK))
        out_ev2_no_toast = ds.classify_share_outcome(best_ev2, [], dom_flipped=True, toast_text="")
        self.assertEqual((out_ev2_no_toast["ledger_status"], out_ev2_no_toast["exit_code"]), (da.STATUS_UNKNOWN_NEED_AUDIT, ds.EXIT_UNKNOWN_AUDIT))

    def test_option_a_chat_note_followup_success_idempotent_fuse_and_skip_on_unconfirmed(self):
        # 1. Real send_share_note_via_chat_tab happy path with fake /chat CDP
        class FakeChatNoteCDP(FakeShareCDP):
            def __init__(self):
                super().__init__(url="https://www.douyin.com/chat")
                self.role = "chat"
                self.target_id = "fake-chat-tid"
                self.enter_sent = False

            def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Dict[str, Any]:
                params = params or {}
                if method == "Input.dispatchKeyEvent" and params.get("type") == "keyDown" and params.get("key") == "Enter":
                    self.enter_sent = True
                    self.events.extend([
                        {"method": "Network.requestWillBeSent", "params": {"requestId": "req_note_1", "type": "Fetch", "request": {"method": "POST", "url": "https://imapi.douyin.com/v1/message/send"}}},
                        {"method": "Network.responseReceived", "params": {"requestId": "req_note_1", "type": "Fetch", "response": {"url": "https://imapi.douyin.com/v1/message/send", "status": 200, "headers": {"Content-Type": "application/x-protobuf"}}}},
                        {"method": "Network.loadingFinished", "params": {"requestId": "req_note_1", "encodedDataLength": 42}},
                    ])
                return super().call(method, params, timeout=timeout)

            def call_js_file(self, js_name: str, args: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Any:
                a = args or {}
                if js_name == "composer.js":
                    return {
                        "ok": True,
                        "found": True,
                        "focused": True,
                        "x": 600.0,
                        "y": 650.0,
                        "rect": {"x": 500, "y": 630, "width": 200, "height": 40},
                        "center": {"x": 600.0, "y": 650.0},
                        "active_tag": "DIV",
                        "engine": "slate",
                        "clean_text": "" if self.enter_sent else "这条视频超有意思",
                        "composer_cleared": self.enter_sent,
                    }
                if js_name == "chat_probe.js" and a.get("action") == "snapshot_baseline":
                    if not self.enter_sent:
                        return {
                            "ok": True,
                            "baseline_tail_msg_key": "7000000000000000100",
                            "baseline_self_count": 1,
                            "baseline_error_icon_count": 0,
                            "tail_msg": {"server_id": "7000000000000000100", "is_from_me": False, "is_delivered": True, "has_failed_icon": False},
                        }
                    return {
                        "ok": True,
                        "baseline_tail_msg_key": "7000000000000000101",
                        "baseline_self_count": 2,
                        "baseline_error_icon_count": 0,
                        "tail_msg": {"server_id": "7000000000000000101", "is_from_me": True, "is_delivered": True, "is_sending": False, "has_failed_icon": False, "kind": "text", "text": "这条视频超有意思"},
                    }
                return super().call_js_file(js_name, args=args, timeout=timeout)

            def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 15.0) -> Any:
                self.eval_exprs.append(expr)
                if "location.href" in expr and len(expr) < 40:
                    return self.url
                if "toastRe" in expr:
                    return ""
                return True

        fake_chat = FakeChatNoteCDP()
        with (
            mock.patch.object(ds, "ensure_chat_tab", return_value={"ok": True, "created": False, "hydrated": True, "target_id": "fake-chat-tid", "url": "https://www.douyin.com/chat"}),
            mock.patch.object(ds, "get_chat_tab", return_value={"id": "fake-chat-tid", "url": "https://www.douyin.com/chat", "webSocketDebuggerUrl": "ws://fake-chat"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_chat) as m_cdp_ctor,
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/chat"}),
            mock.patch.object(safety_rt, "capture_visible_toast", return_value=""),
            mock.patch.object(ds.douyin_chat, "ensure_conversation_open", return_value={"ok": True, "found_via": "visible_list"}),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            nf = ds.send_share_note_via_chat_tab(
                chat_name="测试好友",
                note_text="这条视频超有意思",
                aweme_id="7000000000000000001",
                task_id="task_note_1",
                db_path=self.db_path,
                send_env_file=self.env_path,
            )

        self.assertTrue(nf["ok"] and nf["sent"] and nf["verified"] and nf["note_applied"])
        self.assertEqual(nf["note_via"], "chat_followup")
        self.assertEqual(nf["note_reason"], "sent_via_chat_followup")
        self.assertEqual(nf["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(fake_chat.inserted_texts, ["这条视频超有意思"])
        self.assertTrue(fake_chat.enter_sent)
        self.assertTrue(fake_chat.closed)
        self.assertEqual(m_cdp_ctor.call_args.kwargs.get("role"), "chat")
        note_row = da.get_action("task_note_1", "7000000000000000001:测试好友", "share_note", db_path=self.db_path)
        self.assertEqual(note_row["status"], da.STATUS_CONFIRMED)
        self.assertEqual(cdpmod.check_write_fuse("chat_send", db_path=self.db_path, send_env_file=self.env_path)["count"], 1)

        # 2. Re-calling with same task_id is idempotent (zero chat CDP calls)
        with mock.patch.object(ds, "ensure_chat_tab", side_effect=AssertionError("must skip confirmed share_note")):
            nf_dup = ds.send_share_note_via_chat_tab(
                chat_name="测试好友",
                note_text="这条视频超有意思",
                aweme_id="7000000000000000001",
                task_id="task_note_1",
                db_path=self.db_path,
                send_env_file=self.env_path,
            )
        self.assertTrue(nf_dup["ok"] and nf_dup["already_confirmed"] and nf_dup["note_applied"])
        self.assertFalse(nf_dup["sent"])

        # 3. chat_send fuse tripped blocks follow-up cleanly WITHOUT downgrading confirmed share card!
        _write_send_env(self.env_path, allow_send=True, extra="SEESTARS_FUSE_CHAT_1H=1")
        send_events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "req_cf", "type": "Fetch", "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/im/message/send/"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "req_cf", "type": "Fetch", "response": {"url": "https://www.douyin.com/aweme/v1/web/im/message/send/", "status": 200, "headers": {"Content-Type": "application/json"}}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "req_cf"}},
        ]
        fake_work = FakeShareCDP(
            send_events_on_click=send_events,
            response_bodies={"req_cf": {"body": json.dumps({"status_code": 0}), "base64Encoded": False}},
        )
        args_fuse = _make_args(
            target_pos="7000000000000000002",
            to="测试好友",
            note="会被聊天熔断拦截的附言",
            send=True,
            task_id="task_card_ok_note_fuse",
            screenshot="none",
            no_lock=True,
        )
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_work),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": "https://www.douyin.com/video/7000000000000000002"}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open([_sample_row(0, "测试好友")])),
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=_sample_btn_loc()),
            mock.patch.object(ds, "read_share_button_post_state", return_value={"exists": True, "flipped": True, "button_text": "捎句话", "disabled": False}),
            mock.patch.object(safety_rt, "capture_visible_toast", return_value="分享成功"),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch.object(ds, "ensure_chat_tab", side_effect=AssertionError("fuse must block before opening chat tab")),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res_f, code_f = ds.run_share(args_fuse, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_f, ds.EXIT_OK)
        self.assertTrue(res_f["ok"])
        self.assertEqual(res_f["ledger_status"], da.STATUS_CONFIRMED)
        self.assertFalse(res_f["note_applied"])
        self.assertEqual(res_f["note_via"], "chat_followup")
        self.assertEqual(res_f["note_reason"], "chat_followup_blocked:write_fuse_tripped")
        self.assertEqual(res_f["warning"], "share_card_confirmed_but_note_failed")

        # 4. Unconfirmed share card (UNKNOWN_NEED_AUDIT) MUST NEVER send follow-up note!
        _write_send_env(self.env_path, allow_send=True)
        fake_unk = FakeShareCDP(url="https://www.douyin.com/video/7000000000000000003")
        args_unk = _make_args(
            target_pos="7000000000000000003",
            to="测试好友",
            note="卡片未确认时不该发",
            send=True,
            task_id="task_unk_no_note",
            screenshot="none",
            no_lock=True,
        )
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_unk),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_unk.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open([_sample_row(0, "测试好友")])),
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=_sample_btn_loc()),
            mock.patch.object(ds, "maybe_handle_secondary_share_modal", return_value={"modal_found": False, "note_applied": False, "note_reason": "popover_has_no_note_input", "confirm_clicked": False}),
            mock.patch.object(ds, "read_share_button_post_state", return_value={"exists": True, "flipped": False, "button_text": "分享", "disabled": False}),
            mock.patch.object(ds, "capture_share_toast", return_value=""),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch.object(ds, "send_share_note_via_chat_tab", side_effect=AssertionError("must never send note when card unconfirmed")),
            mock.patch.object(ds.dc.ActionBudget, "cap_timeout", return_value=0.01),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res_u, code_u = ds.run_share(args_unk, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_u, ds.EXIT_UNKNOWN_AUDIT)
        self.assertFalse(res_u["note_applied"])
        self.assertEqual(res_u["note_reason"], "skipped_share_card_not_confirmed")

        # 5. Chat captcha during follow-up escalates exit 3 while keeping share card CONFIRMED
        fake_work_cap = FakeShareCDP(
            url="https://www.douyin.com/video/7000000000000000004",
            send_events_on_click=send_events,
            response_bodies={"req_cf": {"body": json.dumps({"status_code": 0}), "base64Encoded": False}},
        )
        args_cap = _make_args(
            target_pos="7000000000000000004",
            to="测试好友",
            note="附言遇验证码测试",
            send=True,
            task_id="task_card_ok_chat_cap",
            screenshot="none",
            no_lock=True,
        )
        with (
            mock.patch.object(ds, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(ds, "CDPClient", return_value=fake_work_cap),
            mock.patch.object(safety_rt, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_work_cap.url}),
            mock.patch.object(safety_rt, "stop_playback", return_value={"actions": [], "after": {}}),
            mock.patch.object(ds.dc, "detect_page_type", return_value="video"),
            mock.patch.object(ds, "locate_and_prepare_share_trigger", return_value=_sample_trigger_loc("video")),
            mock.patch.object(ds, "open_share_popover_via_hover", return_value=_sample_popover_open([_sample_row(0, "测试好友")])),
            mock.patch.object(ds, "tag_and_prepare_recipient_share_button", return_value=_sample_btn_loc()),
            mock.patch.object(ds, "read_share_button_post_state", return_value={"exists": True, "flipped": True, "button_text": "捎句话", "disabled": False}),
            mock.patch.object(safety_rt, "capture_visible_toast", return_value="分享成功"),
            mock.patch.object(ds, "is_share_popover_open", return_value=False),
            mock.patch.object(ds, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}),
            mock.patch.object(ds, "send_share_note_via_chat_tab", return_value={
                "ok": False, "sent": False, "note_applied": False, "note_via": "chat_followup",
                "note_reason": "chat_captcha_detected", "pause_for_human": True,
            }),
            mock.patch("douyin_share.time.sleep", return_value=None),
        ):
            res_c, code_c = ds.run_share(args_cap, db_path=self.db_path, send_env_file=self.env_path)
        self.assertEqual(code_c, ds.EXIT_CAPTCHA_OR_AUTH)
        self.assertFalse(res_c["ok"])
        self.assertEqual(res_c["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(res_c["warning"], "share_card_confirmed_but_chat_note_paused_for_human")


# ---------------------------------------------------------------------------
# 5. CLI Subparser Integration in bin/douyin-ctl.py
# ---------------------------------------------------------------------------

class TestCtlSubparserIntegration(unittest.TestCase):
    def test_douyin_ctl_registers_share_subparser_and_flags(self):
        ctl = _load_ctl_module()
        parser = ctl.build_parser()

        # Default dry-run
        ns = parser.parse_args(["share", "7000000000000000001", "--to", "测试好友", "--note", "顺手分享", "--no-park"])
        self.assertEqual(ns.cmd, "share")
        self.assertIs(ns.fn, ds.cmd_share)
        self.assertEqual(ns.target_pos, "7000000000000000001")
        self.assertEqual(ns.to, "测试好友")
        self.assertEqual(ns.note, "顺手分享")
        self.assertFalse(ns.send)
        self.assertTrue(ns.no_park)
        self.assertEqual(ns.max_attempts, 2)
        self.assertEqual(ns.timeout, 45.0)
        self.assertEqual(ns.heartbeat, 5.0)

        # --send with --task-id and --audit-retry
        ns2 = parser.parse_args([
            "share", "https://www.douyin.com/note/7000000000000000002",
            "--to", "示例群聊", "--task-id", "t1", "--type", "note",
            "--send", "--audit-retry", "--reuse-if-loaded", "--no-lock",
        ])
        self.assertTrue(ns2.send)
        self.assertTrue(ns2.audit_retry)
        self.assertTrue(ns2.reuse_if_loaded)
        self.assertTrue(ns2.no_lock)
        self.assertEqual(ns2.type, "note")

        # Mutually exclusive --send & --dry-run must fail with exit 2
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args(["share", "7000000000000000001", "--to", "测试好友", "--send", "--dry-run"])
            self.assertEqual(ctx.exception.code, 2)

    def test_douyin_ctl_share_cli_fast_fails_chat_url_and_sensitive_note(self):
        proc_chat = subprocess.run(
            [sys.executable, str(BIN_DIR / "douyin-ctl.py"), "share", "https://www.douyin.com/chat", "--to", "测试好友", "--no-lock"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_chat.returncode, ds.EXIT_INVALID_ARG)
        payload = json.loads(proc_chat.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "refused_chat_url_on_work_tab")

        proc_sens = subprocess.run(
            [sys.executable, str(BIN_DIR / "douyin-ctl.py"), "share", "7000000000000000001", "--to", "测试好友", "--note", "密码: abc", "--no-lock"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_sens.returncode, ds.EXIT_INVALID_ARG)
        payload2 = json.loads(proc_sens.stdout)
        self.assertEqual(payload2["error"], "sensitive_content_matched")


if __name__ == "__main__":
    unittest.main()
