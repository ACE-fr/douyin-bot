#!/usr/bin/env python3
"""
Offline unit tests for douyin_react.py (like & favorite subcommands).
Zero network calls, zero live browser writes, isolated temporary SQLite DB.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BIN_DIR = Path(__file__).resolve().parent.parent / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import douyin_actions as da  # noqa: E402
import douyin_comment as dc  # noqa: E402
import douyin_react as dr  # noqa: E402


def _make_args(action_type: str, **overrides) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    dr.add_react_arguments(parser, action_type)
    args = parser.parse_args([])
    for k, v in overrides.items():
        setattr(args, k, v)
    return args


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
            CREATE TABLE IF NOT EXISTS events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              level TEXT,
              action TEXT,
              detail TEXT,
              created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        con.execute("INSERT OR REPLACE INTO patrol_state(key, value) VALUES('fsm_state', 'IDLE')")
        con.commit()
    finally:
        con.close()
    da.init_schema(db_path)


def _note_dom_snap(action_type: str, active: bool, count_text: str = "13") -> dict:
    spec = dr.get_action_spec(action_type)
    state_str = spec["state_active"] if active else spec["state_inactive"]
    if active:
        fill = "rgb(255, 44, 85)" if action_type == "like" else "rgb(255, 184, 2)"
    else:
        fill = "rgb(255, 255, 255)"
    y = 308.0 if action_type == "like" else 450.0
    svg_y = 316.5 if action_type == "like" else 461.5
    svg_sz = 28.0 if action_type == "like" else 34.0
    return {
        "viewport": {"width": 1280.0, "height": 720.0},
        "state_candidates": [
            {
                "idx": 0,
                "e2e": spec["e2e_attr"],
                "e2e_state": state_str,
                "text": count_text,
                "in_feed_active": False,
                "feed_active_vid": None,
                "in_note_detail": True,
                "display": "block",
                "visibility": "visible",
                "opacity": "1",
                "rect": {"x": 851.0, "y": y, "width": 36.0, "height": 74.0, "top": y, "bottom": y + 74.0, "left": 851.0, "right": 887.0},
                "svg_rect": {"x": 852.0, "y": svg_y, "width": svg_sz, "height": svg_sz, "top": svg_y, "bottom": svg_y + svg_sz, "left": 852.0, "right": 852.0 + svg_sz},
                "svg_viewbox": "0 0 24 24" if action_type == "like" else "0 0 36 36",
                "svg_path_count": 1,
                "svg_fills": [fill],
                "is_lottie": False,
            }
        ],
        "detail_bar": {"exists": False, "aweme_id_attr": None, "has_share_anchor": False, "share_idx": None, "items": []},
    }


def _video_dom_snap(
    action_type: str,
    active: bool,
    aweme_id: str = "7000000000000000003",
    count_text: str = "8",
    collect_x: float = 305.0,
) -> dict:
    spec = dr.get_action_spec(action_type)
    state_str = spec["state_active"] if active else spec["state_inactive"]
    if active:
        fill = "rgb(255, 44, 85)" if action_type == "like" else "rgb(255, 184, 2)"
    else:
        fill = "rgb(255, 255, 255)"
    return {
        "viewport": {"width": 1280.0, "height": 720.0},
        "state_candidates": [
            {
                "idx": 0,
                "e2e": spec["e2e_attr"],
                "e2e_state": state_str,
                "text": count_text,
                "in_feed_active": False,
                "feed_active_vid": None,
                "in_note_detail": False,
                "display": "block",
                "visibility": "visible",
                "opacity": "1",
                "rect": {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0, "top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
                "svg_rect": {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0, "top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
                "svg_viewbox": "0 0 24 24" if action_type == "like" else "0 0 36 36",
                "svg_path_count": 1,
                "svg_fills": [fill],
                "is_lottie": False,
            }
        ],
        "detail_bar": {
            "exists": True,
            "aweme_id_attr": aweme_id,
            "has_share_anchor": True,
            "share_idx": 3,
            "items": [
                {
                    "idx": 0,
                    "e2e": None,
                    "text": count_text if action_type == "like" else "8",
                    "display": "flex",
                    "visibility": "visible",
                    "opacity": "1",
                    "rect": {"x": 155.0, "y": 637.1, "width": 51.0, "height": 46.0, "top": 637.1, "bottom": 683.1, "left": 155.0, "right": 206.0},
                    "svg_rect": {"x": 155.0, "y": 637.1, "width": 42.0, "height": 42.0, "top": 637.1, "bottom": 679.1, "left": 155.0, "right": 197.0},
                    "svg_viewbox": "0 0 90 94",
                },
                {
                    "idx": 1,
                    "e2e": None,
                    "text": "5",
                    "display": "flex",
                    "visibility": "visible",
                    "opacity": "1",
                    "rect": {"x": 230.0, "y": 637.1, "width": 51.0, "height": 46.0, "top": 637.1, "bottom": 683.1, "left": 230.0, "right": 281.0},
                    "svg_rect": {"x": 230.0, "y": 637.1, "width": 42.0, "height": 42.0, "top": 637.1, "bottom": 679.1, "left": 230.0, "right": 272.0},
                    "svg_viewbox": "0 0 99 99",
                },
                {
                    "idx": 2,
                    "e2e": None,
                    "text": count_text if action_type == "favorite" else "收藏",
                    "display": "flex",
                    "visibility": "visible",
                    "opacity": "1",
                    "rect": {"x": collect_x, "y": 637.1, "width": 72.0, "height": 46.0, "top": 637.1, "bottom": 683.1, "left": collect_x, "right": collect_x + 72.0},
                    "svg_rect": {"x": collect_x, "y": 637.1, "width": 42.0, "height": 42.0, "top": 637.1, "bottom": 679.1, "left": collect_x, "right": collect_x + 42.0},
                    "svg_viewbox": "0 0 100 100",
                },
                {
                    "idx": 3,
                    "e2e": "video-share-icon-container",
                    "text": "分享",
                    "display": "flex",
                    "visibility": "visible",
                    "opacity": "1",
                    "rect": {"x": collect_x + 96.0, "y": 637.1, "width": 72.0, "height": 46.0, "top": 637.1, "bottom": 683.1, "left": collect_x + 96.0, "right": collect_x + 168.0},
                    "svg_rect": {"x": collect_x + 96.0, "y": 637.1, "width": 42.0, "height": 42.0, "top": 637.1, "bottom": 679.1, "left": collect_x + 96.0, "right": collect_x + 138.0},
                    "svg_viewbox": "0 0 99 99",
                },
            ],
        },
    }


class TestColorAndCountParsing(unittest.TestCase):
    def test_parse_rgb(self):
        self.assertEqual(dr.parse_rgb("rgb(255, 44, 85)"), (255, 44, 85, 1.0))
        self.assertEqual(dr.parse_rgb("rgba(255, 255, 255, 0.6)"), (255, 255, 255, 0.6))
        self.assertEqual(dr.parse_rgb("rgb(255, 184, 2)"), (255, 184, 2, 1.0))
        self.assertIsNone(dr.parse_rgb("none"))
        self.assertIsNone(dr.parse_rgb(""))

    def test_classify_svg_color_like(self):
        self.assertEqual(dr.classify_svg_color("like", ["rgb(255, 44, 85)"]), "active")
        self.assertEqual(dr.classify_svg_color("like", ["rgb(254, 44, 85)"]), "active")
        self.assertEqual(dr.classify_svg_color("like", ["rgb(255, 255, 255)"]), "inactive")
        self.assertEqual(dr.classify_svg_color("like", ["rgba(255, 255, 255, 0.9)"]), "inactive")
        # Gold star color must NOT be classified as liked!
        self.assertEqual(dr.classify_svg_color("like", ["rgb(255, 184, 2)"]), "unknown")
        self.assertEqual(dr.classify_svg_color("like", ["rgb(100, 100, 100)"]), "unknown")
        # Multi-path Lottie skips color check cleanly
        self.assertEqual(dr.classify_svg_color("like", ["rgb(255, 255, 255)", "rgb(255, 44, 85)"], is_lottie=True), "skipped_lottie")

    def test_classify_svg_color_favorite(self):
        self.assertEqual(dr.classify_svg_color("favorite", ["rgb(255, 184, 2)"]), "active")
        self.assertEqual(dr.classify_svg_color("favorite", ["rgb(250, 206, 21)"]), "active")
        self.assertEqual(dr.classify_svg_color("favorite", ["rgb(255, 255, 255)"]), "inactive")
        # Red heart color must NOT be classified as collected!
        self.assertEqual(dr.classify_svg_color("favorite", ["rgb(255, 44, 85)"]), "unknown")
        self.assertEqual(dr.classify_svg_color("favorite", ["rgb(0, 128, 255)"]), "unknown")
        self.assertEqual(dr.classify_svg_color("favorite", ["rgb(0, 0, 0)"], is_lottie=True), "skipped_lottie")

    def test_count_parsing_and_compare(self):
        c0 = dr.parse_count_text("收藏", "收藏")
        self.assertEqual((c0["value"], c0["exact"]), (0, True))
        c1 = dr.parse_count_text("1", "收藏")
        cmp1 = dr.compare_counts(c0, c1)
        self.assertEqual((cmp1["delta"], cmp1["increased"]), (1, True))

        c_abbr_b = dr.parse_count_text("1.1万", "赞")
        c_abbr_a = dr.parse_count_text("1.1万", "赞")
        self.assertTrue(c_abbr_b["abbreviated"])
        cmp_abbr = dr.compare_counts(c_abbr_b, c_abbr_a)
        self.assertIsNone(cmp_abbr["increased"])
        self.assertEqual(cmp_abbr["note"], "abbreviated_count_cannot_detect_plus_1")

        cmp_exact = dr.compare_counts(dr.parse_count_text("1500", "收藏"), dr.parse_count_text("1501", "收藏"))
        self.assertEqual((cmp_exact["delta"], cmp_exact["increased"]), (1, True))


class TestStateAnchorAndEvaluation(unittest.TestCase):
    def test_select_state_anchor_filters_mismatched_feed_vid(self):
        cands = [
            {
                "idx": 0, "e2e": "video-player-collect", "e2e_state": "video-player-is-collected",
                "in_feed_active": True, "feed_active_vid": "9999999999999999999",
                "rect": {"width": 36, "height": 74}, "display": "block", "visibility": "visible", "opacity": "1",
            },
            {
                "idx": 1, "e2e": "video-player-collect", "e2e_state": "video-player-no-collect",
                "in_feed_active": True, "feed_active_vid": "7000000000000000003",
                "rect": {"width": 36, "height": 74}, "display": "block", "visibility": "visible", "opacity": "1",
            },
        ]
        sel, rej, err = dr.select_state_anchor(cands, expected_aweme_id="7000000000000000003")
        self.assertIsNone(err)
        self.assertEqual(sel["idx"], 1)
        self.assertEqual(len(rej), 1)

    def test_select_state_anchor_rejects_contradictory_same_tier(self):
        cands = [
            {"idx": 0, "e2e_state": "video-player-is-collected", "in_note_detail": True, "rect": {"width": 36, "height": 74}},
            {"idx": 1, "e2e_state": "video-player-no-collect", "in_note_detail": True, "rect": {"width": 0, "height": 0}},
        ]
        sel, _, err = dr.select_state_anchor(cands, expected_aweme_id="7000000000000000004")
        self.assertIsNone(sel)
        self.assertIn("contradictory_state_anchors", err)

    def test_evaluate_like_and_favorite_states_and_conflicts(self):
        # Clean liked video with XHR match
        anchor_like = _video_dom_snap("like", active=True, count_text="8")["state_candidates"][0]
        res = dr.evaluate_action_state("like", anchor_like, detail_xhr={"user_digged": 1, "digg_count": 8})
        self.assertEqual(res["state"], "active")
        self.assertTrue(res["reliable"])

        # Clean uncollected note (no detail XHR on /note/)
        anchor_fav = _note_dom_snap("favorite", active=False, count_text="收藏")["state_candidates"][0]
        res2 = dr.evaluate_action_state("favorite", anchor_fav, detail_xhr=None)
        self.assertEqual(res2["state"], "inactive")
        self.assertTrue(res2["reliable"])

        # Clean collected favorite
        anchor_fav_on = _note_dom_snap("favorite", active=True, count_text="1")["state_candidates"][0]
        res3 = dr.evaluate_action_state("favorite", anchor_fav_on, detail_xhr={"collect_stat": 1, "collect_count": 1})
        self.assertEqual(res3["state"], "active")
        self.assertTrue(res3["reliable"])

        # Asymmetric wrong e2e-state string ("video-player-is-collect" instead of "video-player-is-collected") -> unclear
        bad_attr = dict(anchor_fav_on, e2e_state="video-player-is-collect")
        res_bad = dr.evaluate_action_state("favorite", bad_attr)
        self.assertEqual(res_bad["state"], "unclear")

        # Tier D RGB mismatch NEVER vetoes Tier B data-e2e-state (v2.1 Redline #4!)
        color_conflict = dict(anchor_fav, svg_fills=["rgb(255, 184, 2)"])
        res_cc = dr.evaluate_action_state("favorite", color_conflict)
        self.assertEqual(res_cc["state"], "inactive")
        self.assertTrue(res_cc["reliable"])
        self.assertEqual(res_cc["winning_tier"], "B")
        self.assertTrue(any("tier_d_mismatch" in w for w in res_cc["degraded_warnings"]))

        # DOM vs XHR conflict -> unclear
        res_xc = dr.evaluate_action_state("favorite", anchor_fav, detail_xhr={"collect_stat": 1})
        self.assertEqual(res_xc["state"], "unclear")
        self.assertIn("xhr_dom_conflict", res_xc["reason"])

        # Missing anchor -> unclear
        res_missing = dr.evaluate_action_state("like", None)
        self.assertEqual(res_missing["state"], "unclear")


class TestClickTargetSelection(unittest.TestCase):
    def test_note_selects_visible_e2e_button(self):
        snap_like = _note_dom_snap("like", active=False)
        loc_like = dr.select_click_target("like", snap_like["state_candidates"], snap_like["detail_bar"], "7000000000000000004")
        self.assertTrue(loc_like["found"])
        self.assertEqual(loc_like["source"], "video-player-e2e")
        self.assertEqual(loc_like["click_point"], {"x": 866.0, "y": 330.5})

        snap_fav = _note_dom_snap("favorite", active=False)
        loc_fav = dr.select_click_target("favorite", snap_fav["state_candidates"], snap_fav["detail_bar"], "7000000000000000004")
        self.assertTrue(loc_fav["found"])
        self.assertEqual(loc_fav["source"], "video-player-e2e")
        self.assertEqual(loc_fav["click_point"], {"x": 869.0, "y": 478.5})

    def test_video_selects_detail_bar_dynamically(self):
        # Small counts: collect at x=305 -> SVG center x=326.0
        snap1 = _video_dom_snap("favorite", active=False, collect_x=305.0)
        loc1 = dr.select_click_target("favorite", snap1["state_candidates"], snap1["detail_bar"], "7000000000000000003")
        self.assertTrue(loc1["found"])
        self.assertEqual(loc1["source"], "detail-video-info-share-anchor")
        self.assertEqual(loc1["detail_item_idx"], 2)
        self.assertTrue(loc1["viewbox_matched"])
        self.assertEqual(loc1["click_point"], {"x": 326.0, "y": 658.1})

        # Large counts (e.g. 1.1万 / 236 / 1500): collect shifts right to x=351.1 -> center x=372.1
        snap2 = _video_dom_snap("favorite", active=False, aweme_id="7000000000000000001", count_text="1500", collect_x=351.1)
        loc2 = dr.select_click_target("favorite", snap2["state_candidates"], snap2["detail_bar"], "7000000000000000001")
        self.assertTrue(loc2["found"])
        self.assertEqual(loc2["click_point"], {"x": 372.1, "y": 658.1})

        # Like on video: idx=0, viewBox="0 0 90 94", center x=176.0
        snap_like = _video_dom_snap("like", active=False)
        loc_like = dr.select_click_target("like", snap_like["state_candidates"], snap_like["detail_bar"], "7000000000000000003")
        self.assertTrue(loc_like["found"])
        self.assertEqual(loc_like["detail_item_idx"], 0)
        self.assertTrue(loc_like["viewbox_matched"])
        self.assertEqual(loc_like["click_point"], {"x": 176.0, "y": 658.1})

    def test_video_rejects_mismatched_aweme_id_and_supports_viewbox_fallback(self):
        snap = _video_dom_snap("favorite", active=False, aweme_id="1111111111111111111")
        loc_bad = dr.select_click_target("favorite", snap["state_candidates"], snap["detail_bar"], "7000000000000000003")
        self.assertFalse(loc_bad["found"])
        self.assertIn("aweme_mismatch", loc_bad["reason"])

        # Share anchor missing -> falls back to unique Lottie viewBox "0 0 100 100"
        snap_fb = _video_dom_snap("favorite", active=False)
        snap_fb["detail_bar"]["has_share_anchor"] = False
        snap_fb["detail_bar"]["share_idx"] = None
        loc_fb = dr.select_click_target("favorite", snap_fb["state_candidates"], snap_fb["detail_bar"], "7000000000000000003")
        self.assertTrue(loc_fb["found"])
        self.assertEqual(loc_fb["source"], "detail-video-info-viewbox-fallback")
        self.assertEqual(loc_fb["click_point"], {"x": 326.0, "y": 658.1})


class TestSubmitPayloadAndOutcomeClassification(unittest.TestCase):
    def test_parse_submit_payload_digg_and_collect(self):
        # Digg: status_code=0 with is_digg=0 or 1 is valid; missing is_digg becomes -1 (matches Douyin frontend)
        p_ok0 = dr.parse_submit_payload("like", {"status_code": 0, "is_digg": 0}, 200)
        self.assertEqual(p_ok0["effective_status_code"], 0)
        p_ok1 = dr.parse_submit_payload("like", {"status_code": 0, "is_digg": 1}, 200)
        self.assertEqual(p_ok1["effective_status_code"], 0)
        p_missing = dr.parse_submit_payload("like", {"status_code": 0}, 200)
        self.assertEqual(p_missing["effective_status_code"], -1)

        # Collect: status_code=0 without is_digg is valid; 3009008 is rate-limit; 8 is auth error
        c_ok = dr.parse_submit_payload("favorite", {"status_code": 0, "status_msg": ""}, 200)
        self.assertEqual(c_ok["effective_status_code"], 0)
        c_fast = dr.parse_submit_payload("favorite", {"status_code": 3009008, "status_msg": "收藏速度太快啦"}, 200)
        self.assertEqual(c_fast["effective_status_code"], 3009008)
        self.assertTrue(c_fast["is_rate_limit"])
        c_unlogin = dr.parse_submit_payload("favorite", {"status_code": 8, "status_msg": "请登录"}, 200)
        self.assertTrue(c_unlogin["is_auth_error"])

    def test_classify_react_outcome_matrix(self):
        active_st = {"state": "active"}
        inactive_st = {"state": "inactive"}
        inc = {"increased": True}
        abbr = {"increased": None}

        # 1. Dual verified (XHR + DOM)
        r1 = dr.classify_react_outcome(
            "favorite",
            dr.parse_submit_payload("favorite", {"status_code": 0}, 200),
            [],
            active_st,
            inc,
        )
        self.assertTrue(r1["ok"] and r1["dual_verified"])
        self.assertEqual((r1["ledger_status"], r1["exit_code"]), (da.STATUS_CONFIRMED, dr.EXIT_OK))

        # 2. XHR rejected (3009008) overrides optimistic DOM flip -> FAILED_DEFINITE
        r2 = dr.classify_react_outcome(
            "favorite",
            dr.parse_submit_payload("favorite", {"status_code": 3009008, "status_msg": "收藏速度太快啦"}, 200),
            [],
            active_st,
            inc,
        )
        self.assertFalse(r2["ok"])
        self.assertEqual((r2["ledger_status"], r2["exit_code"]), (da.STATUS_FAILED_DEFINITE, dr.EXIT_FAILED_DEFINITE))
        self.assertTrue(r2.get("rate_limited"))

        # 3. Auth error code 8 -> PAUSED_FOR_HUMAN + exit 3
        r3 = dr.classify_react_outcome(
            "favorite",
            dr.parse_submit_payload("favorite", {"status_code": 8, "status_msg": "未登录"}, 200),
            [],
            inactive_st,
            abbr,
        )
        self.assertTrue(r3["pause_for_human"])
        self.assertEqual((r3["ledger_status"], r3["exit_code"]), (da.STATUS_FAILED_DEFINITE, dr.EXIT_CAPTCHA_OR_AUTH))

        # 4. Digg status_code=0 missing is_digg -> FAILED_DEFINITE
        r4 = dr.classify_react_outcome(
            "like",
            dr.parse_submit_payload("like", {"status_code": 0}, 200),
            [],
            inactive_st,
            abbr,
        )
        self.assertEqual((r4["ledger_status"], r4["exit_code"]), (da.STATUS_FAILED_DEFINITE, dr.EXIT_FAILED_DEFINITE))

        # 5. Network loadingFailed + optimistic DOM flip -> UNKNOWN_NEED_AUDIT (never blindly CONFIRMED)
        r5 = dr.classify_react_outcome(
            "favorite",
            None,
            [{"request_id": "r1", "error_text": "net::ERR_CONNECTION_RESET"}],
            active_st,
            inc,
        )
        self.assertEqual((r5["ledger_status"], r5["exit_code"]), (da.STATUS_UNKNOWN_NEED_AUDIT, dr.EXIT_UNKNOWN_AUDIT))

        # 6. No XHR & no DOM flip -> UNKNOWN_NEED_AUDIT
        r6 = dr.classify_react_outcome("like", None, [], inactive_st, abbr)
        self.assertEqual((r6["ledger_status"], r6["exit_code"]), (da.STATUS_UNKNOWN_NEED_AUDIT, dr.EXIT_UNKNOWN_AUDIT))

        # 7. Clean DOM flip with zero network errors when XHR missed -> CONFIRMED
        r7 = dr.classify_react_outcome("like", None, [], active_st, inc)
        self.assertTrue(r7["ok"])
        self.assertEqual((r7["ledger_status"], r7["exit_code"]), (da.STATUS_CONFIRMED, dr.EXIT_OK))

        # 8. HTTP 502 -> UNKNOWN_NEED_AUDIT
        r8 = dr.classify_react_outcome("favorite", dr.parse_submit_payload("favorite", None, 502), [], active_st, inc)
        self.assertEqual((r8["ledger_status"], r8["exit_code"]), (da.STATUS_UNKNOWN_NEED_AUDIT, dr.EXIT_UNKNOWN_AUDIT))

        # 9. Post-click captcha without XHR -> exit 3 + pause_for_human
        r9 = dr.classify_react_outcome("like", None, [], inactive_st, abbr, post_captcha=True)
        self.assertTrue(r9["pause_for_human"])
        self.assertEqual((r9["ledger_status"], r9["exit_code"]), (da.STATUS_FAILED_DEFINITE, dr.EXIT_CAPTCHA_OR_AUTH))


class TestNetworkCapture(unittest.TestCase):
    def test_captures_digg_collect_and_detail_base64(self):
        for action_type, path, body_obj in (
            ("like", "/aweme/v1/web/commit/item/digg/?device_platform=webapp", {"status_code": 0, "is_digg": 0}),
            ("favorite", "/aweme/v1/web/aweme/collect/?device_platform=webapp", {"status_code": 0, "status_msg": ""}),
        ):
            net = dr.ReactNetworkCapture(action_type)
            encoded_sub = base64.b64encode(json.dumps(body_obj).encode()).decode()
            detail_obj = {
                "status_code": 0,
                "aweme_detail": {
                    "aweme_id": "7000000000000000003",
                    "user_digged": 1,
                    "collect_stat": 0,
                    "statistics": {"digg_count": 8, "collect_count": 0},
                },
            }
            fake_cdp = mock.MagicMock()
            fake_cdp.events = [
                {"method": "Network.responseReceived", "params": {"requestId": "d1", "response": {"url": "https://www-hj.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=7000000000000000003", "status": 200}}},
                {"method": "Network.loadingFinished", "params": {"requestId": "d1"}},
                {"method": "Network.requestWillBeSent", "params": {"requestId": "s1", "request": {"method": "POST", "url": f"https://www-hj.douyin.com{path}"}}},
                {"method": "Network.responseReceived", "params": {"requestId": "s1", "response": {"url": f"https://www-hj.douyin.com{path}", "status": 200}}},
                {"method": "Network.loadingFinished", "params": {"requestId": "s1"}},
            ]

            def _call(method, params=None, timeout=4.0):
                if method == "Network.getResponseBody":
                    if params["requestId"] == "d1":
                        return {"body": json.dumps(detail_obj), "base64Encoded": False}
                    if params["requestId"] == "s1":
                        return {"body": encoded_sub, "base64Encoded": True}
                return {}

            fake_cdp.call.side_effect = _call
            net.collect(fake_cdp)
            self.assertEqual(fake_cdp.events, [])
            det = net.get_detail_for_aweme("7000000000000000003")
            self.assertEqual(det["user_digged"], 1)
            self.assertEqual(det["collect_stat"], 0)
            self.assertEqual(len(net.submit_responses), 1)
            self.assertEqual(net.submit_responses[0]["effective_status_code"], 0)


class TestMockedRunReactEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        self.env_file = self.tmp_dir / "send.env"
        _init_temp_state_db(self.db_path)
        self.env_file.write_text("SEESTARS_ALLOW_SEND=1\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _patch_browser(
        self,
        action_type: str,
        url: str,
        aweme_id: str,
        initial_active: bool,
        post_click_active: bool = True,
        submit_payload: dict | None = None,
        initial_unclear: bool = False,
        occlusion_ok: bool = True,
        hit_login_modal: bool = False,
        captcha_detected: bool = False,
        page_type: str = "video",
        detail_xhr: dict | None = None,
    ):
        state_box = {"clicked": 0, "active": initial_active, "parked": False, "network_enable_params": None}

        class FakeCDP:
            def __init__(self, ws_url, role="work", target_id="T_WORK", **kw):
                self.events = []
                self.target_id = target_id
                self.role = role

            def call(self, method, params=None, timeout=15.0):
                if method == "Network.enable":
                    state_box["network_enable_params"] = params
                return {}

            def bring_to_front(self):
                pass

            def pump_events(self, duration=0.25):
                pass

            def eval_js(self, expr, **kw):
                if "location.href" in expr:
                    return url
                return True

            def call_js_fn(self, fn_decl, args=None, **kw):
                return self.eval_js(fn_decl, **kw)

            def human_click(self, x, y):
                state_box["clicked"] += 1
                state_box["active"] = post_click_active

            def capture_jpeg(self, out_path, quality=75):
                return {"path": str(out_path), "bytes": 1234}

            def close(self):
                pass

        def _fake_read_state(cdp, net, atype, aweme_id=aweme_id, check_xhr=True):
            active = state_box["active"]
            count_text = ("9" if active else "8") if atype == "like" else ("1" if active else "收藏")
            snap = (
                _note_dom_snap(atype, active=active, count_text=count_text)
                if page_type == "note"
                else _video_dom_snap(atype, active=active, aweme_id=aweme_id, count_text=count_text)
            )
            if initial_unclear and state_box["clicked"] == 0:
                snap["state_candidates"][0]["e2e_state"] = "unknown-state"
            anchor, rej, err = dr.select_state_anchor(snap["state_candidates"], expected_aweme_id=aweme_id)
            ev = dr.evaluate_action_state(atype, anchor, detail_xhr=detail_xhr if check_xhr else None, check_xhr=check_xhr, anchor_error=err)
            ev["anchor_tier"] = anchor.get("tier_label") if anchor else None
            ev["anchor_visible"] = bool(anchor.get("visible")) if anchor else False
            ev["anchor_rejected"] = rej
            return ev, snap

        def _fake_locate(cdp, atype, aid, dom_snap, allow_scroll=True):
            loc = dr.select_click_target(atype, dom_snap["state_candidates"], dom_snap["detail_bar"], expected_aweme_id=aid)
            if loc.get("found"):
                loc["scrolled"] = False
                loc["rect_before"] = [155.0, 637.1, 51.0, 46.0]
                loc["rect_after"] = [155.0, 637.1, 51.0, 46.0]
                loc["occlusion"] = {
                    "ok": occlusion_ok,
                    "inside": occlusion_ok,
                    "in_header": False,
                    "hit_is_login_or_captcha": hit_login_modal,
                }
            return loc

        def _fake_collect(self_net, cdp, include_unfinished_submit=False):
            if state_box["clicked"] > 0 and submit_payload is not None and not self_net.submit_responses:
                self_net.submit_requests.append({"request_id": "req1", "method": "POST", "url": self_net.spec["submit_path_hint"]})
                self_net.submit_responses.append(dr.parse_submit_payload(self_net.action_type, submit_payload, 200))

        def _fake_park(cdp, tid):
            state_box["parked"] = True
            return {"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}

        stack = [
            mock.patch.object(dc, "get_work_tab", return_value={"id": "T_WORK", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(dc, "CDPClient", FakeCDP),
            mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": captcha_detected, "login_expired": False, "unavailable": False, "url": url, "title": "test"}),
            mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": ["media_element_pause"], "after": {"all_media_paused": True}}),
            mock.patch.object(dc, "detect_page_type", return_value=page_type),
            mock.patch.object(dc, "park_work_and_refocus_chat", side_effect=_fake_park),
            mock.patch.object(dr, "read_react_state", side_effect=_fake_read_state),
            mock.patch.object(dr, "locate_and_prepare_button", side_effect=_fake_locate),
            mock.patch.object(dr.ReactNetworkCapture, "collect", _fake_collect),
            mock.patch.object(dr.time, "sleep", return_value=None),
        ]
        return state_box, stack

    def test_static_gates_before_browser(self):
        # 1. --send missing --task-id -> exit 2
        res, code = dr.run_react("favorite", _make_args("favorite", target_opt="7000000000000000003", send=True), db_path=self.db_path, send_env_file=self.env_file)
        self.assertEqual(code, dr.EXIT_INVALID_ARG)
        self.assertEqual(res["error"], "missing_--task-id_required_for_--send")

        # 2. /chat refused -> exit 2
        res, code = dr.run_react("like", _make_args("like", target_opt="https://www.douyin.com/chat"), db_path=self.db_path, send_env_file=self.env_file)
        self.assertEqual(code, dr.EXIT_INVALID_ARG)
        self.assertEqual(res["error"], "refused_chat_url_on_work_tab")

        # 3. send.env=0 blocks --send -> exit 5
        self.env_file.write_text("SEESTARS_ALLOW_SEND=0\n", encoding="utf-8")
        res, code = dr.run_react("like", _make_args("like", target_opt="7000000000000000003", task_id="t1", send=True), db_path=self.db_path, send_env_file=self.env_file)
        self.assertEqual(code, dr.EXIT_BLOCKED_GATE)
        self.assertEqual(res["error"], "blocked_by_send_env")

        # 4. PAUSED_FOR_HUMAN blocks --send -> exit 3
        self.env_file.write_text("SEESTARS_ALLOW_SEND=1\n", encoding="utf-8")
        con = sqlite3.connect(str(self.db_path))
        con.execute("UPDATE patrol_state SET value='PAUSED_FOR_HUMAN' WHERE key='fsm_state'")
        con.commit()
        con.close()
        res, code = dr.run_react("favorite", _make_args("favorite", target_opt="7000000000000000003", task_id="t1", send=True), db_path=self.db_path, send_env_file=self.env_file)
        self.assertEqual(code, dr.EXIT_CAPTCHA_OR_AUTH)

    def test_already_active_send_zero_clicks_and_marks_confirmed(self):
        aweme_id = "7000000000000000003"
        url = f"https://www.douyin.com/video/{aweme_id}"
        sb, patches = self._patch_browser("like", url, aweme_id, initial_active=True, detail_xhr={"user_digged": 1, "digg_count": 8})
        for p in patches:
            p.start()
        try:
            args = _make_args("like", target_opt=url, task_id="t-already", send=True)
            res, code = dr.run_react("like", args, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(code, dr.EXIT_OK)
        self.assertTrue(res["ok"] and res["already"])
        self.assertEqual(res["status"], "already")
        self.assertFalse(res["clicked"])
        self.assertEqual(sb["clicked"], 0)
        self.assertTrue(sb["parked"])
        row = da.get_action("t-already", aweme_id, "like", db_path=self.db_path)
        self.assertEqual(row["status"], da.STATUS_CONFIRMED)
        self.assertEqual(row["attempt_count"], 0)
        self.assertEqual(row["detail"], "already_active_remote")

        # Separate action_type ("favorite") on same (task_id, aweme_id) is independent!
        self.assertIsNone(da.get_action("t-already", aweme_id, "favorite", db_path=self.db_path))

    def test_dry_run_zero_clicks_and_zero_ledger_writes(self):
        aweme_id = "7000000000000000004"
        url = f"https://www.douyin.com/note/{aweme_id}"
        sb, patches = self._patch_browser("favorite", url, aweme_id, initial_active=False, page_type="note")
        for p in patches:
            p.start()
        try:
            args = _make_args("favorite", target_opt=url, task_id="t-dry", screenshot="none")
            res, code = dr.run_react("favorite", args, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(code, dr.EXIT_OK)
        self.assertTrue(res["ok"] and res["dry_run"] and res["would_click"])
        self.assertEqual(res["status"], "would_click")
        self.assertFalse(res["clicked"])
        self.assertEqual(sb["clicked"], 0)
        self.assertTrue(sb["parked"])
        self.assertEqual(sb["network_enable_params"], dr.cdpmod.NETWORK_ENABLE_PARAMS)
        self.assertIsNone(da.get_action("t-dry", aweme_id, "favorite", db_path=self.db_path))

    def test_unclear_state_aborts_without_clicking(self):
        aweme_id = "7000000000000000003"
        url = f"https://www.douyin.com/video/{aweme_id}"
        sb, patches = self._patch_browser("favorite", url, aweme_id, initial_active=False, initial_unclear=True)
        for p in patches:
            p.start()
        try:
            args = _make_args("favorite", target_opt=url, task_id="t-unclear", send=True)
            res, code = dr.run_react("favorite", args, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(code, dr.EXIT_FAILED_DEFINITE)
        self.assertEqual(res["error"], "state_unclear_refuse_click")
        self.assertEqual(sb["clicked"], 0)
        self.assertIsNone(da.get_action("t-unclear", aweme_id, "favorite", db_path=self.db_path))

    def test_real_send_single_click_dual_verified_and_second_run_short_circuits(self):
        aweme_id = "7000000000000000003"
        url = f"https://www.douyin.com/video/{aweme_id}"
        sb, patches = self._patch_browser(
            "favorite", url, aweme_id,
            initial_active=False,
            post_click_active=True,
            submit_payload={"status_code": 0, "status_msg": ""},
            detail_xhr={"collect_stat": 0, "collect_count": 0},
        )
        for p in patches:
            p.start()
        try:
            args = _make_args("favorite", target_opt=url, task_id="t-fav-real", send=True)
            res, code = dr.run_react("favorite", args, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(code, dr.EXIT_OK)
        self.assertTrue(res["ok"] and res["dual_verified"] and res["clicked"])
        self.assertEqual(res["count_change"]["delta"], 1)
        self.assertEqual(sb["clicked"], 1)
        row = da.get_action("t-fav-real", aweme_id, "favorite", db_path=self.db_path)
        self.assertEqual((row["status"], row["attempt_count"]), (da.STATUS_CONFIRMED, 1))

        # Second run with same task_id short-circuits BEFORE opening browser!
        with mock.patch.object(dc, "get_work_tab", side_effect=AssertionError("Should not open browser")):
            res2, code2 = dr.run_react("favorite", args, db_path=self.db_path, send_env_file=self.env_file)
        self.assertEqual(code2, dr.EXIT_OK)
        self.assertTrue(res2["already_confirmed"])
        self.assertFalse(res2["clicked"])

    def test_unknown_need_audit_blocks_retry_until_audit_retry(self):
        aweme_id = "7000000000000000004"
        url = f"https://www.douyin.com/note/{aweme_id}"
        # Attempt 1: click happens, no XHR and DOM stays inactive -> UNKNOWN_NEED_AUDIT (exit 6)
        sb1, p1 = self._patch_browser("like", url, aweme_id, initial_active=False, post_click_active=False, submit_payload=None, page_type="note")
        for p in p1:
            p.start()
        try:
            args = _make_args("like", target_opt=url, task_id="t-unk", send=True)
            res1, code1 = dr.run_react("like", args, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in p1:
                p.stop()
        self.assertEqual(code1, dr.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(sb1["clicked"], 1)
        self.assertEqual(da.get_action("t-unk", aweme_id, "like", db_path=self.db_path)["status"], da.STATUS_UNKNOWN_NEED_AUDIT)

        # Retry without --audit-retry -> blocked before browser (exit 5)
        with mock.patch.object(dc, "get_work_tab", side_effect=AssertionError("Must not open browser")):
            res_blk, code_blk = dr.run_react("like", args, db_path=self.db_path, send_env_file=self.env_file)
        self.assertEqual(code_blk, dr.EXIT_BLOCKED_GATE)
        self.assertEqual(res_blk["error"], "blocked_by_ledger_state")

        # Audit retry when remote is confirmed STILL inactive -> releases & clicks once & succeeds!
        sb2, p2 = self._patch_browser(
            "like", url, aweme_id,
            initial_active=False, post_click_active=True,
            submit_payload={"status_code": 0, "is_digg": 0}, page_type="note",
        )
        for p in p2:
            p.start()
        try:
            args_retry = _make_args("like", target_opt=url, task_id="t-unk", send=True, audit_retry=True)
            res2, code2 = dr.run_react("like", args_retry, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in p2:
                p.stop()
        self.assertEqual(code2, dr.EXIT_OK)
        self.assertTrue(res2["dual_verified"])
        self.assertEqual(sb2["clicked"], 1)
        row = da.get_action("t-unk", aweme_id, "like", db_path=self.db_path)
        self.assertEqual((row["status"], row["attempt_count"]), (da.STATUS_CONFIRMED, 2))

    def test_login_modal_occlusion_refuses_click_and_pauses_fsm(self):
        aweme_id = "7000000000000000003"
        url = f"https://www.douyin.com/video/{aweme_id}"
        sb, patches = self._patch_browser("like", url, aweme_id, initial_active=False, occlusion_ok=False, hit_login_modal=True)
        for p in patches:
            p.start()
        try:
            args = _make_args("like", target_opt=url, task_id="t-modal", send=True)
            res, code = dr.run_react("like", args, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(code, dr.EXIT_CAPTCHA_OR_AUTH)
        self.assertEqual(res["error"], "occluded_by_login_or_captcha_refused")
        self.assertEqual(sb["clicked"], 0)
        self.assertTrue(sb["parked"])
        self.assertEqual(dc.db_get_state("fsm_state", db_path=self.db_path), "PAUSED_FOR_HUMAN")

    def test_audit_retry_confirms_already_active_zero_clicks_and_blocks_unclear(self):
        aweme_id = "7000000000000000003"
        url = f"https://www.douyin.com/video/{aweme_id}"
        da.claim("t-aud", aweme_id, "favorite", db_path=self.db_path)
        da.mark("t-aud", aweme_id, "favorite", da.STATUS_UNKNOWN_NEED_AUDIT, detail="prev_timeout", db_path=self.db_path)

        # Case A: remote audit is unclear -> refuse retry (exit 5), zero clicks, ledger stays UNKNOWN_NEED_AUDIT
        sb_u, pu = self._patch_browser("favorite", url, aweme_id, initial_active=False, initial_unclear=True)
        for p in pu:
            p.start()
        try:
            args = _make_args("favorite", target_opt=url, task_id="t-aud", send=True, audit_retry=True)
            res_u, code_u = dr.run_react("favorite", args, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in pu:
                p.stop()
        self.assertEqual(code_u, dr.EXIT_BLOCKED_GATE)
        self.assertEqual(res_u["error"], "audit_not_reliable_refuse_retry")
        self.assertEqual(sb_u["clicked"], 0)
        self.assertEqual(da.get_action("t-aud", aweme_id, "favorite", db_path=self.db_path)["status"], da.STATUS_UNKNOWN_NEED_AUDIT)

        # Case B: remote audit sees already collected -> marks CONFIRMED with ZERO clicks (exit 0)!
        sb_a, pa = self._patch_browser("favorite", url, aweme_id, initial_active=True, detail_xhr={"collect_stat": 1, "collect_count": 1})
        for p in pa:
            p.start()
        try:
            res_a, code_a = dr.run_react("favorite", args, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in pa:
                p.stop()
        self.assertEqual(code_a, dr.EXIT_OK)
        self.assertTrue(res_a["already"] and not res_a["clicked"])
        self.assertEqual(sb_a["clicked"], 0)
        row = da.get_action("t-aud", aweme_id, "favorite", db_path=self.db_path)
        self.assertEqual((row["status"], row["detail"]), (da.STATUS_CONFIRMED, "audit_confirmed_active_remote"))

    def test_captcha_page_aborts_exit_3_and_sets_paused_for_human(self):
        aweme_id = "7000000000000000003"
        url = f"https://www.douyin.com/video/{aweme_id}"
        sb, patches = self._patch_browser("like", url, aweme_id, initial_active=False, captcha_detected=True)
        for p in patches:
            p.start()
        try:
            args = _make_args("like", target_opt=url, task_id="t-cap", send=True)
            res, code = dr.run_react("like", args, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(code, dr.EXIT_CAPTCHA_OR_AUTH)
        self.assertEqual(res["error"], "captcha_detected")
        self.assertEqual(sb["clicked"], 0)
        self.assertTrue(sb["parked"])
        self.assertEqual(dc.db_get_state("fsm_state", db_path=self.db_path), "PAUSED_FOR_HUMAN")


class TestCLIAndLockCompat(unittest.TestCase):
    def test_cli_flag_mutual_exclusion_and_lock_reentrancy(self):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd", required=True)
        dr.register_react_subparsers(sub)

        a1 = parser.parse_args(["like", "7000000000000000003"])
        self.assertFalse(a1.send)
        self.assertEqual(dr._resolve_target_arg(a1), "7000000000000000003")

        a2 = parser.parse_args(["favorite", "--target", "https://www.douyin.com/note/7000000000000000004", "--task-id", "t1", "--send"])
        self.assertTrue(a2.send)
        self.assertEqual(a2.task_id, "t1")

        # --send and --dry-run mutually exclusive
        with self.assertRaises(SystemExit):
            parser.parse_args(["like", "7000000000000000003", "--send", "--dry-run"])

        # Duplicate positional + --target rejected
        a_dup = parser.parse_args(["like", "7000000000000000003", "--target", "7000000000000000003"])
        with self.assertRaises(ValueError):
            dr._resolve_target_arg(a_dup)

        # Lock env re-entrancy
        with mock.patch.dict(os.environ, {"DOUYIN_REACT_LOCKED": "1"}):
            self.assertTrue(dr._already_under_lock())

        # comment-like subcommand registration & args
        a3 = parser.parse_args(["comment-like", "7000000000000000003", "--cid", "7000000000000000201"])
        self.assertFalse(a3.send)
        self.assertEqual(a3.cid, "7000000000000000201")
        a4 = parser.parse_args(["comment-like", "7000000000000000003", "--match", "路人甲:好看", "--task-id", "t2", "--send"])
        self.assertTrue(a4.send)
        self.assertEqual(a4.match, "路人甲:好看")
        with self.assertRaises(SystemExit):
            parser.parse_args(["comment-like", "7000000000000000003", "--cid", "7000000000000000201", "--send", "--dry-run"])


class TestErrorTranslationAndCommentLike(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        self.env_file = self.tmp_dir / "send.env"
        _init_temp_state_db(self.db_path)
        self.env_file.write_text("SEESTARS_ALLOW_SEND=1\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_error_translation_and_toast_in_classify_react_outcome(self):
        inactive_st = {"state": "inactive"}
        abbr = {"increased": None}

        # Rate limit 3009008 -> structured fields + backward-compatible reason
        r_rl = dr.classify_react_outcome(
            "favorite",
            dr.parse_submit_payload("favorite", {"status_code": 3009008, "status_msg": "收藏速度太快啦"}, 200),
            [],
            inactive_st,
            abbr,
            toast_text="操作太快了，休息一下",
        )
        self.assertFalse(r_rl["ok"])
        self.assertEqual(r_rl["error_code"], 3009008)
        self.assertEqual(r_rl["error_category"], "rate_limited")
        self.assertIn("限流", r_rl["human_message"])
        self.assertFalse(r_rl["retryable"])
        self.assertEqual(r_rl["toast_text"], "操作太快了，休息一下")
        self.assertTrue(r_rl["reason"].startswith("favorite_rejected:code=3009008:"))

        # Comment-like target missing 3002001
        r_miss = dr.classify_react_outcome(
            "comment_like",
            dr.parse_submit_payload("comment_like", {"status_code": 3002001, "status_msg": ""}, 200),
            [],
            inactive_st,
            abbr,
            toast_text="该评论已删除",
        )
        self.assertEqual(r_miss["error_code"], 3002001)
        self.assertEqual(r_miss["error_category"], "target_missing")
        self.assertIn("不存在", r_miss["human_message"])
        self.assertEqual(r_miss["exit_code"], dr.EXIT_FAILED_DEFINITE)

        # Unknown error code with toast fallback
        r_toast = dr.classify_react_outcome(
            "comment_like",
            dr.parse_submit_payload("comment_like", {"status_code": 912345, "status_msg": ""}, 200),
            [],
            inactive_st,
            abbr,
            toast_text="操作过于频繁请稍后再试",
        )
        self.assertEqual(r_toast["error_code"], 912345)
        self.assertEqual(r_toast["error_category"], "rate_limited")
        self.assertTrue(r_toast["rate_limited"])
        self.assertEqual(r_toast["toast_text"], "操作过于频繁请稍后再试")

    def test_comment_like_state_evaluation_and_ledger_key(self):
        aweme_id = "7000000000000000003"
        cid = "7000000000000000201"
        self.assertEqual(dr.resolve_react_ledger_key("like", aweme_id, cid=cid), aweme_id)
        self.assertEqual(dr.resolve_react_ledger_key("comment_like", aweme_id, cid=cid), f"{aweme_id}:{cid}")

        # Clean inactive (fiber + live SVG rgba(255,255,255,0.6) + XHR user_digged=0)
        btn_off = {"active_signal": None, "inactive_signal": True, "svg_fills": ["rgba(255, 255, 255, 0.6)"], "text": "5"}
        ev_off = dr.evaluate_comment_like_state(btn_off, xhr_comment={"user_digged": 0, "digg_count": 5})
        self.assertEqual(ev_off["state"], "inactive")
        self.assertTrue(ev_off["reliable"])
        self.assertEqual(ev_off["count"]["value"], 5)

        # Clean active (fiber + Douyin red heart + XHR user_digged=1)
        btn_on = {"active_signal": True, "inactive_signal": None, "svg_fills": ["rgb(254, 44, 85)"], "text": "6"}
        ev_on = dr.evaluate_comment_like_state(btn_on, xhr_comment={"user_digged": 1, "digg_count": 6})
        self.assertEqual(ev_on["state"], "active")
        self.assertTrue(ev_on["reliable"])

        # Color-only fallback without fiber
        btn_color_only = {"active_signal": None, "inactive_signal": None, "svg_fills": ["rgba(255, 255, 255, 0.6)"], "text": "赞"}
        ev_col = dr.evaluate_comment_like_state(btn_color_only, xhr_comment=None)
        self.assertEqual(ev_col["state"], "inactive")
        self.assertEqual(ev_col["count"]["value"], 0)

        # Tier D RGB mismatch NEVER vetoes Tier B attr/e2e state (v2.1 Redline #4!)
        btn_bad_col = {"active_signal": None, "inactive_signal": True, "svg_fills": ["rgb(254, 44, 85)"], "text": "5"}
        ev_c1 = dr.evaluate_comment_like_state(btn_bad_col)
        self.assertEqual(ev_c1["state"], "inactive")
        self.assertTrue(ev_c1["reliable"])
        self.assertEqual(ev_c1["winning_tier"], "B")
        self.assertTrue(any("tier_d_mismatch" in w for w in ev_c1["degraded_warnings"]))

        # DOM vs XHR conflict -> unclear (zero clicks!)
        ev_c2 = dr.evaluate_comment_like_state(btn_off, xhr_comment={"user_digged": 1})
        self.assertEqual(ev_c2["state"], "unclear")
        self.assertIn("xhr_dom_conflict", ev_c2["reason"])

        # Missing button -> unclear
        self.assertEqual(dr.evaluate_comment_like_state(None)["state"], "unclear")

        # Network capture for comment_like (/aweme/v1/web/comment/digg/)
        net = dr.ReactNetworkCapture("comment_like")
        fake_cdp = mock.MagicMock()
        fake_cdp.events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "c1", "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/comment/digg/?aid=6383"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "c1", "response": {"url": "https://www.douyin.com/aweme/v1/web/comment/digg/?aid=6383", "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "c1"}},
        ]
        fake_cdp.call.return_value = {"body": json.dumps({"status_code": 0, "status_msg": ""}), "base64Encoded": False}
        net.collect(fake_cdp)
        self.assertEqual(len(net.submit_responses), 1)
        self.assertEqual(net.submit_responses[0]["effective_status_code"], 0)

    def _patch_comment_like_browser(
        self,
        url: str,
        aweme_id: str,
        cid: str,
        initial_active: bool,
        post_click_active: bool = True,
        submit_payload: dict | None = None,
        initial_unclear: bool = False,
        toast_text: str = "",
    ):
        state_box = {"clicked": 0, "active": initial_active, "parked": False, "network_enable_params": None}

        class FakeCDP:
            def __init__(self, ws_url, role="work", target_id="T_WORK", **kw):
                self.events = []
                self.target_id = target_id
                self.role = role

            def call(self, method, params=None, timeout=15.0):
                if method == "Network.enable":
                    state_box["network_enable_params"] = params
                return {}

            def bring_to_front(self):
                pass

            def pump_events(self, duration=0.25):
                pass

            def eval_js(self, expr, **kw):
                if "location.href" in expr:
                    return url
                return True

            def call_js_fn(self, fn_decl, args=None, **kw):
                return self.eval_js(fn_decl, **kw)

            def human_click(self, x, y):
                state_box["clicked"] += 1
                state_box["active"] = post_click_active

            def capture_jpeg(self, out_path, quality=75):
                return {"path": str(out_path), "bytes": 1234}

            def close(self):
                pass

        def _fake_read_cl_state(cdp, net, btn_nonce, target_cid="", aweme_id="", check_xhr=True):
            if initial_unclear and state_box["clicked"] == 0:
                return dr.evaluate_comment_like_state(None), None
            act = state_box["active"]
            dom_btn = {
                "active_signal": True if act else None,
                "inactive_signal": None if act else True,
                "svg_fills": ["rgb(254, 44, 85)" if act else "rgba(255, 255, 255, 0.6)"],
                "text": "6" if act else "5",
                "fiber_cid": cid,
                "rect": {"x": 200.0, "y": 400.0, "width": 40.0, "height": 24.0},
            }
            xhr_c = {"user_digged": 1 if act else 0, "digg_count": 6 if act else 5} if check_xhr else None
            return dr.evaluate_comment_like_state(dom_btn, xhr_comment=xhr_c, check_xhr=check_xhr), dom_btn

        def _fake_collect(self_net, cdp, include_unfinished_submit=False):
            if state_box["clicked"] > 0 and submit_payload is not None and not self_net.submit_responses:
                self_net.submit_requests.append({"request_id": "req1", "method": "POST", "url": "/aweme/v1/web/comment/digg/"})
                self_net.submit_responses.append(dr.parse_submit_payload("comment_like", submit_payload, 200))

        def _fake_park(cdp, tid):
            state_box["parked"] = True
            return {"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}

        find_hit = {
            "found": True,
            "target_comment": {"cid": cid, "author": "路人甲", "text": "评论内容", "dom_idx": 0, "source": "dom_fiber"},
            "item_nonce": "titem_cl_1",
            "scroll_steps": 0,
            "checked_count": 1,
        }
        loc_ok = {
            "found": True,
            "source": "comment-item-like-p",
            "scrolled": False,
            "click_point": {"x": 212.0, "y": 412.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False, "hit_is_login_or_captcha": False},
        }
        patches = [
            mock.patch.object(dc, "get_work_tab", return_value={"id": "T_WORK", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(dc, "CDPClient", FakeCDP),
            mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": url, "title": "test"}),
            mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}),
            mock.patch.object(dc, "detect_page_type", return_value="video"),
            mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}),
            mock.patch.object(dc, "scroll_and_find_comment_item", return_value=find_hit),
            mock.patch.object(dc, "park_work_and_refocus_chat", side_effect=_fake_park),
            mock.patch.object(dr, "tag_comment_like_button", return_value="tbtn_cl_1"),
            mock.patch.object(dr, "read_comment_like_state", side_effect=_fake_read_cl_state),
            mock.patch.object(dr, "prepare_comment_like_button", return_value=loc_ok),
            mock.patch.object(dr.ReactNetworkCapture, "collect", _fake_collect),
            mock.patch.object(dr.cdpmod, "capture_visible_toast", return_value=toast_text),
            mock.patch.object(dr.cdpmod, "clear_element_tag", return_value=None),
            mock.patch.object(dr.time, "sleep", return_value=None),
        ]
        return state_box, patches

    def test_comment_like_static_validation(self):
        # Missing both --cid and --match -> exit 2
        res, code = dr.run_react("comment_like", _make_args("comment_like", target_opt="7000000000000000003"), db_path=self.db_path, send_env_file=self.env_file)
        self.assertEqual(code, dr.EXIT_INVALID_ARG)
        self.assertEqual(res["error"], "missing_--cid_or_--match")

        # Invalid non-numeric --cid -> exit 2
        res2, code2 = dr.run_react("comment_like", _make_args("comment_like", target_opt="7000000000000000003", cid="abc"), db_path=self.db_path, send_env_file=self.env_file)
        self.assertEqual(code2, dr.EXIT_INVALID_ARG)
        self.assertIn("invalid_cid", res2["error"])

    def test_comment_like_already_unclear_dry_run_send_and_reject(self):
        aweme_id = "7000000000000000003"
        cid = "7000000000000000201"
        url = f"https://www.douyin.com/video/{aweme_id}"

        # 1. Already liked -> ZERO clicks, status="already", exit 0
        sb1, p1 = self._patch_comment_like_browser(url, aweme_id, cid, initial_active=True)
        for p in p1:
            p.start()
        try:
            res1, code1 = dr.run_react(
                "comment_like",
                _make_args("comment_like", target_opt=url, cid=cid, task_id="t-cl-alr", send=True),
                db_path=self.db_path, send_env_file=self.env_file,
            )
        finally:
            for p in p1:
                p.stop()
        self.assertEqual(code1, dr.EXIT_OK)
        self.assertEqual(res1["status"], "already")
        self.assertEqual(sb1["clicked"], 0)
        self.assertEqual(da.get_action("t-cl-alr", f"{aweme_id}:{cid}", "comment_like", db_path=self.db_path)["status"], da.STATUS_CONFIRMED)

        # 2. Unclear state -> ZERO clicks, exit 4
        sb2, p2 = self._patch_comment_like_browser(url, aweme_id, cid, initial_active=False, initial_unclear=True)
        for p in p2:
            p.start()
        try:
            res2, code2 = dr.run_react(
                "comment_like",
                _make_args("comment_like", target_opt=url, cid=cid, task_id="t-cl-unk", send=True),
                db_path=self.db_path, send_env_file=self.env_file,
            )
        finally:
            for p in p2:
                p.stop()
        self.assertEqual(code2, dr.EXIT_FAILED_DEFINITE)
        self.assertEqual(res2["error"], "state_unclear_refuse_click")
        self.assertEqual(sb2["clicked"], 0)

        # 3. Dry-run -> ZERO clicks, ZERO ledger write, status="would_click"
        sb3, p3 = self._patch_comment_like_browser(url, aweme_id, cid, initial_active=False)
        for p in p3:
            p.start()
        try:
            res3, code3 = dr.run_react(
                "comment_like",
                _make_args("comment_like", target_opt=url, cid=cid, task_id="t-cl-dry", screenshot="none"),
                db_path=self.db_path, send_env_file=self.env_file,
            )
        finally:
            for p in p3:
                p.stop()
        self.assertEqual(code3, dr.EXIT_OK)
        self.assertTrue(res3["dry_run"] and res3["would_click"])
        self.assertEqual(sb3["clicked"], 0)
        self.assertEqual(sb3["network_enable_params"], dr.cdpmod.NETWORK_ENABLE_PARAMS)
        self.assertIsNone(da.get_action("t-cl-dry", f"{aweme_id}:{cid}", "comment_like", db_path=self.db_path))

        # 4. Real --send -> single click, dual verified, ledger scoped to aweme_id:cid, second run short-circuits
        sb4, p4 = self._patch_comment_like_browser(
            url, aweme_id, cid, initial_active=False, post_click_active=True,
            submit_payload={"status_code": 0, "status_msg": ""},
        )
        for p in p4:
            p.start()
        try:
            args_real = _make_args("comment_like", target_opt=url, cid=cid, task_id="t-cl-real", send=True)
            res4, code4 = dr.run_react("comment_like", args_real, db_path=self.db_path, send_env_file=self.env_file)
        finally:
            for p in p4:
                p.stop()
        self.assertEqual(code4, dr.EXIT_OK)
        self.assertTrue(res4["ok"] and res4["dual_verified"] and res4["clicked"])
        self.assertEqual(sb4["clicked"], 1)
        self.assertEqual(res4["ledger_target"], f"{aweme_id}:{cid}")
        self.assertEqual(da.get_action("t-cl-real", f"{aweme_id}:{cid}", "comment_like", db_path=self.db_path)["status"], da.STATUS_CONFIRMED)
        self.assertIsNone(da.get_action("t-cl-real", aweme_id, "like", db_path=self.db_path))

        with mock.patch.object(dc, "get_work_tab", side_effect=AssertionError("Should short-circuit before browser")):
            res4b, code4b = dr.run_react("comment_like", args_real, db_path=self.db_path, send_env_file=self.env_file)
        self.assertEqual(code4b, dr.EXIT_OK)
        self.assertTrue(res4b["already_confirmed"])

        # 5. Real --send rejected by backend (3002001) + toast capture -> translated error, FAILED_DEFINITE, exit 4
        sb5, p5 = self._patch_comment_like_browser(
            url, aweme_id, cid, initial_active=False, post_click_active=False,
            submit_payload={"status_code": 3002001, "status_msg": ""},
            toast_text="该评论已被删除",
        )
        for p in p5:
            p.start()
        try:
            res5, code5 = dr.run_react(
                "comment_like",
                _make_args("comment_like", target_opt=url, cid=cid, task_id="t-cl-rej", send=True),
                db_path=self.db_path, send_env_file=self.env_file,
            )
        finally:
            for p in p5:
                p.stop()
        self.assertEqual(code5, dr.EXIT_FAILED_DEFINITE)
        self.assertFalse(res5["ok"])
        self.assertEqual(res5["error_code"], 3002001)
        self.assertEqual(res5["error_category"], "target_missing")
        self.assertIn("不存在", res5["human_message"])
        self.assertEqual(res5["toast_text"], "该评论已被删除")
        self.assertFalse(res5["retryable"])
        self.assertEqual(da.get_action("t-cl-rej", f"{aweme_id}:{cid}", "comment_like", db_path=self.db_path)["status"], da.STATUS_FAILED_DEFINITE)


def _article_dom_snap(action_type: str, active: bool = False, aweme_id: str = "7000000000000000009", missing_collect_anchor: bool = False) -> dict:
    """Synthetic /article/ DOM snapshot matching live Pi DOM (hidden 0x0 e2e anchors + 3-item detail bar: like/comment/share)."""
    spec = dr.get_action_spec(action_type)
    e2e_state = spec["state_active"] if active else spec["state_inactive"]
    state_cands = []
    if not (action_type == "favorite" and missing_collect_anchor):
        state_cands = [{
            "idx": 0,
            "e2e": spec["e2e_attr"],
            "e2e_state": e2e_state,
            "text": "1" if active else ("赞" if action_type == "like" else "收藏"),
            "in_feed_active": False,
            "feed_active_vid": None,
            "in_note_detail": False,
            "display": "block",
            "visibility": "visible",
            "opacity": "1",
            "rect": {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0, "top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
            "svg_rect": {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0},
            "svg_viewbox": "",
            "svg_path_count": 0,
            "svg_fills": [],
            "is_lottie": False,
        }]
    return {
        "viewport": {"width": 1280.0, "height": 720.0},
        "state_candidates": state_cands,
        "detail_bar": {
            "exists": True,
            "aweme_id_attr": aweme_id,
            "has_share_anchor": True,
            "share_idx": 2,
            "items": [
                {
                    "idx": 0, "e2e": None, "text": "2", "display": "flex", "visibility": "visible", "opacity": "1",
                    "rect": {"x": 160.0, "y": 500.0, "width": 52.0, "height": 46.0, "top": 500.0, "bottom": 546.0, "left": 160.0, "right": 212.0},
                    "svg_rect": {"x": 160.0, "y": 500.0, "width": 42.0, "height": 42.0, "top": 500.0, "bottom": 542.0, "left": 160.0, "right": 202.0},
                    "svg_viewbox": "0 0 90 94",
                },
                {
                    "idx": 1, "e2e": None, "text": "3", "display": "flex", "visibility": "visible", "opacity": "1",
                    "rect": {"x": 235.0, "y": 500.0, "width": 52.0, "height": 46.0, "top": 500.0, "bottom": 546.0, "left": 235.0, "right": 287.0},
                    "svg_rect": {"x": 235.0, "y": 500.0, "width": 42.0, "height": 42.0, "top": 500.0, "bottom": 542.0, "left": 235.0, "right": 277.0},
                    "svg_viewbox": "0 0 99 99",
                },
                {
                    "idx": 2, "e2e": "video-share-icon-container", "text": "分享", "display": "flex", "visibility": "visible", "opacity": "1",
                    "rect": {"x": 310.0, "y": 500.0, "width": 60.0, "height": 46.0, "top": 500.0, "bottom": 546.0, "left": 310.0, "right": 370.0},
                    "svg_rect": {"x": 310.0, "y": 500.0, "width": 42.0, "height": 42.0, "top": 500.0, "bottom": 542.0, "left": 310.0, "right": 352.0},
                    "svg_viewbox": "0 0 99 99",
                },
            ],
        },
    }


class TestArticleAndBugfixRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        self.env_file = self.tmp_dir / "send.env"
        _init_temp_state_db(self.db_path)
        self.env_file.write_text("SEESTARS_ALLOW_SEND=1\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_bug5_article_three_item_detail_bar_like_works_favorite_refuses_misclick(self):
        aweme_id = "7000000000000000009"
        snap_like = _article_dom_snap("like", active=False, aweme_id=aweme_id)
        loc_like = dr.select_click_target("like", snap_like["state_candidates"], snap_like["detail_bar"], expected_aweme_id=aweme_id)
        self.assertTrue(loc_like["found"])
        self.assertEqual(loc_like["detail_item_idx"], 0)
        self.assertEqual(loc_like["svg_viewbox"], "0 0 90 94")
        self.assertEqual(loc_like["click_point"], {"x": 181.0, "y": 521.0})

        # Favorite MUST return found=False (NEVER mis-click comment [1] or share [2]!)
        snap_fav = _article_dom_snap("favorite", active=False, aweme_id=aweme_id)
        loc_fav = dr.select_click_target("favorite", snap_fav["state_candidates"], snap_fav["detail_bar"], expected_aweme_id=aweme_id)
        self.assertFalse(loc_fav["found"])
        self.assertIn("detail_bar_target_not_found", loc_fav["reason"])

        # Priority 2A also rejects viewBox mismatch on 4-item bars so wrong icon is never clicked
        bad_bar = _video_dom_snap("favorite", active=False, aweme_id=aweme_id)
        bad_bar["detail_bar"]["items"][2]["svg_viewbox"] = "0 0 99 99"
        loc_bad = dr.select_click_target("favorite", bad_bar["state_candidates"], bad_bar["detail_bar"], expected_aweme_id=aweme_id)
        self.assertFalse(loc_bad["found"])
        self.assertTrue(any("detail_bar_viewbox_mismatch" in r.get("reason", "") for r in loc_bad["rejected"]))

    def test_bug5_run_react_favorite_on_article_returns_unsupported_zero_clicks(self):
        aweme_id = "7000000000000000009"
        url = f"https://www.douyin.com/article/{aweme_id}"
        for missing_anchor, send_mode, task_id in (
            (False, False, "t-art-dry"),
            (False, True, "t-art-send"),
            (True, False, "t-art-unclear"),
        ):
            clicked = {"n": 0}

            class FakeCDP:
                def __init__(self, ws_url, role="work", target_id="T_ART", **kw):
                    self.events = []
                    self.target_id = target_id
                    self.role = role

                def call(self, method, params=None, timeout=15.0):
                    return {}

                def bring_to_front(self):
                    pass

                def pump_events(self, duration=0.25):
                    pass

                def eval_js(self, expr, **kw):
                    if "location.href" in expr:
                        return url
                    return True

                def call_js_fn(self, fn_decl, args=None, **kw):
                    return self.eval_js(fn_decl, **kw)

                def human_click(self, x, y):
                    clicked["n"] += 1

                def close(self):
                    pass

            snap = _article_dom_snap("favorite", active=False, aweme_id=aweme_id, missing_collect_anchor=missing_anchor)
            anchor, rej, err = dr.select_state_anchor(snap["state_candidates"], expected_aweme_id=aweme_id)
            ev = dr.evaluate_action_state("favorite", anchor, detail_xhr={"collect_stat": 0, "collect_count": 0}, check_xhr=True, anchor_error=err)

            with mock.patch.object(dc, "get_work_tab", return_value={"id": "T_ART", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
                 mock.patch.object(dc, "CDPClient", FakeCDP), \
                 mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": url, "title": "article"}), \
                 mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
                 mock.patch.object(dc, "detect_page_type", return_value="article"), \
                 mock.patch.object(dr, "read_react_state", return_value=(ev, snap)), \
                 mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}), \
                 mock.patch.object(dr.time, "sleep", return_value=None):
                res, code = dr.run_react(
                    "favorite",
                    _make_args("favorite", target_opt=url, task_id=task_id, send=send_mode),
                    db_path=self.db_path,
                    send_env_file=self.env_file,
                )

            self.assertEqual(code, dr.EXIT_FAILED_DEFINITE)
            self.assertFalse(res["ok"])
            self.assertEqual(res["page_type"], "article")
            self.assertEqual(res["error"], "favorite_unsupported_on_article")
            self.assertEqual(res["error_category"], "unsupported_on_article")
            self.assertIn("长文", res["human_message"])
            self.assertFalse(res["retryable"])
            self.assertEqual(clicked["n"], 0)
            if send_mode:
                row = da.get_action(task_id, aweme_id, "favorite", db_path=self.db_path)
                self.assertEqual(row["status"], da.STATUS_FAILED_DEFINITE)
            else:
                self.assertIsNone(da.get_action(task_id, aweme_id, "favorite", db_path=self.db_path))

    def test_bug5e_article_like_hydration_waits_for_digg_anchor_and_read_react_state_retries_once(self):
        aweme_id = "7000000000000000009"
        url = f"https://www.douyin.com/article/{aweme_id}"
        captured_hydrate_js = {}
        captured_hydrate_args = {}

        for act in ("like", "favorite"):
            exprs = []
            call_js_args = []

            class FakeCDP:
                def __init__(self, ws_url, role="work", target_id="T_HYD", **kw):
                    self.events = []
                    self.target_id = target_id
                    self.role = role

                def call(self, method, params=None, timeout=15.0):
                    return {}

                def bring_to_front(self):
                    pass

                def pump_events(self, duration=0.25):
                    pass

                def eval_js(self, expr, **kw):
                    exprs.append(expr)
                    if "location.href" in expr:
                        return url
                    return True

                def call_js_fn(self, fn_decl, args=None, **kw):
                    call_js_args.append((fn_decl, dict(args or {})))
                    return True

                def close(self):
                    pass

            snap = _article_dom_snap(act, active=False, aweme_id=aweme_id)
            anchor, _, err = dr.select_state_anchor(snap["state_candidates"], expected_aweme_id=aweme_id)
            ev = dr.evaluate_action_state(act, anchor, detail_xhr={"user_digged": 0, "collect_stat": 0}, check_xhr=True, anchor_error=err)
            with mock.patch.object(dc, "get_work_tab", return_value={"id": "T_HYD", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
                 mock.patch.object(dc, "CDPClient", FakeCDP), \
                 mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": url}), \
                 mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
                 mock.patch.object(dc, "detect_page_type", return_value="article"), \
                 mock.patch.object(dr, "read_react_state", return_value=(ev, snap)), \
                 mock.patch.object(dr, "locate_and_prepare_button", return_value={"found": True, "source": "detail-video-info-viewbox-fallback", "click_point": {"x": 181.0, "y": 521.0}, "occlusion": {"ok": True}}), \
                 mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}), \
                 mock.patch.object(dr.time, "sleep", return_value=None):
                dr.run_react(act, _make_args(act, target_opt=url, screenshot="none"), db_path=self.db_path, send_env_file=self.env_file)
            captured_hydrate_js[act] = "\n".join(exprs)
            captured_hydrate_args[act] = list(call_js_args)

        # like MUST NOT take the /article/ hasDetailBar early-exit before video-player-digg mounts!
        self.assertTrue(any(a.get("allow_article_early") is False for _, a in captured_hydrate_args["like"]))
        # favorite MAY take the /article/ hasDetailBar early-exit (no visible collect button on /article/)
        self.assertTrue(any(a.get("allow_article_early") is True for _, a in captured_hydrate_args["favorite"]))

        # read_react_state retries once when initial anchor hasn't mounted yet (fixes /article/ like race)
        empty_snap = {"viewport": {"width": 1280.0, "height": 720.0}, "state_candidates": [], "detail_bar": {"exists": True, "items": []}}
        ready_snap = _article_dom_snap("like", active=False, aweme_id=aweme_id)
        fake_cdp = mock.MagicMock()
        fake_net = mock.MagicMock()
        fake_net.get_detail_for_aweme.return_value = {"user_digged": 0, "digg_count": 2}
        with mock.patch.object(dr, "collect_react_dom_snapshot", side_effect=[empty_snap, ready_snap]) as m_snap, \
             mock.patch.object(dr.time, "sleep", return_value=None):
            ev_retry, snap_retry = dr.read_react_state(fake_cdp, fake_net, "like", aweme_id=aweme_id, check_xhr=True)
        self.assertEqual(m_snap.call_count, 2)
        self.assertEqual(ev_retry["state"], "inactive")
        self.assertTrue(ev_retry["reliable"])
        self.assertEqual(snap_retry, ready_snap)

    def test_bug3_and_bug1_comment_like_on_note_and_timeout_and_cli_flags(self):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd", required=True)
        dr.register_react_subparsers(sub)
        for subcmd, extra in (
            ("like", []),
            ("favorite", []),
            ("comment-like", ["--cid", "7000000000000000201"]),
        ):
            parsed = parser.parse_args([subcmd, "7000000000000000009", "--type", "article", "--timeout", "25", "--heartbeat", "4"] + extra)
            self.assertEqual(parsed.type, "article")
            self.assertEqual(parsed.timeout, 25.0)
            self.assertEqual(parsed.heartbeat, 4.0)

        # comment-like timeout on /note/ returns structured timeout_exceeded (retryable=True, exit 4)
        aweme_id = "7000000000000000004"
        url = f"https://www.douyin.com/note/{aweme_id}"
        fake_cdp = mock.MagicMock()
        fake_cdp.target_id = "T_NOTE"
        fake_cdp.events = []
        fake_cdp.eval_js.side_effect = lambda expr, **kw: url if "location.href" in expr else True
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "T_NOTE", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
             mock.patch.object(dc, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": url}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="note"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "note_click_comment_tab", "clicked": True, "label": "评论(60022)", "visible_items": 7}), \
             mock.patch.object(dc, "scroll_and_find_comment_item", return_value={"found": False, "timed_out": True, "reason": "timeout_exceeded", "scroll_steps": 6, "checked_count": 20}), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}), \
             mock.patch.object(dr.time, "sleep", return_value=None):
            res_to, code_to = dr.run_react(
                "comment_like",
                _make_args("comment_like", target_opt=url, cid="7000000000000000201", task_id="t-cl-to", timeout=5.0, heartbeat=2.0),
                db_path=self.db_path,
                send_env_file=self.env_file,
            )
        self.assertEqual(code_to, dr.EXIT_FAILED_DEFINITE)
        self.assertTrue(res_to["timed_out"])
        self.assertEqual(res_to["error"], "timeout_exceeded")
        self.assertEqual(res_to["error_category"], "timeout")
        self.assertTrue(res_to["retryable"])
        self.assertEqual(res_to["page_type"], "note")

    def test_item2_network_capture_ignores_options_preflight_and_tracks_raw_body_meta(self):
        net = dr.ReactNetworkCapture("comment_like")
        fake_cdp = mock.MagicMock()
        post_body = json.dumps({"status_code": 0, "status_msg": ""})
        fake_cdp.events = [
            # CORS OPTIONS preflight must be ignored completely (even across responseReceived/loadingFinished)
            {"method": "Network.requestWillBeSent", "params": {"requestId": "req_opt", "type": "Preflight", "request": {"method": "OPTIONS", "url": "https://www.douyin.com/aweme/v1/web/comment/digg?aid=6383"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "req_opt", "type": "Preflight", "response": {"url": "https://www.douyin.com/aweme/v1/web/comment/digg?aid=6383", "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "req_opt"}},
            # First real POST returns empty 200
            {"method": "Network.requestWillBeSent", "params": {"requestId": "req_empty", "type": "XHR", "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/comment/digg?aid=6383"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "req_empty", "type": "XHR", "response": {"url": "https://www.douyin.com/aweme/v1/web/comment/digg?aid=6383", "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "req_empty"}},
            # Second real POST returns valid status_code=0 JSON
            {"method": "Network.requestWillBeSent", "params": {"requestId": "req_ok", "type": "XHR", "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/comment/digg?aid=6383"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "req_ok", "type": "XHR", "response": {"url": "https://www.douyin.com/aweme/v1/web/comment/digg?aid=6383", "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "req_ok"}},
        ]

        def _fake_body(method, params, timeout=4.0):
            rid = params["requestId"]
            self.assertNotEqual(rid, "req_opt", "OPTIONS preflight must never have getResponseBody called")
            if rid == "req_empty":
                return {"body": "", "base64Encoded": False}
            return {"body": post_body, "base64Encoded": False}

        fake_cdp.call.side_effect = _fake_body
        net.collect(fake_cdp)

        self.assertEqual(len(net.submit_requests), 2)
        self.assertTrue(all(r["method"] == "POST" for r in net.submit_requests))
        self.assertEqual(len(net.submit_responses), 2)
        by_len = {r["raw_body_len"]: r for r in net.submit_responses}
        self.assertIn(0, by_len)
        self.assertFalse(by_len[0]["parse_ok"])
        self.assertEqual(by_len[0]["raw_body_preview"], "")
        self.assertEqual(by_len[0]["method"], "POST")
        self.assertIn(len(post_body), by_len)
        self.assertTrue(by_len[len(post_body)]["parse_ok"])
        self.assertEqual(by_len[len(post_body)]["effective_status_code"], 0)
        # pick_best_submit_response always prefers parsed JSON receipt over empty 200
        best = net.pick_best_submit_response()
        self.assertTrue(best["parse_ok"])
        self.assertEqual(best["effective_status_code"], 0)

    def test_item2_classify_empty_200_reverted_vs_unreverted(self):
        empty_200 = dr.parse_submit_payload("comment_like", None, 200, raw_body_len=0, raw_body_preview="", method="POST")
        # 1. Empty 200 + optimistic DOM reverted to inactive -> FAILED_DEFINITE (exit 4)
        out_rev = dr.classify_react_outcome(
            "comment_like", empty_200, [], {"state": "inactive"}, {"increased": False}, toast_text=""
        )
        self.assertFalse(out_rev["ok"])
        self.assertEqual(out_rev["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(out_rev["exit_code"], dr.EXIT_FAILED_DEFINITE)
        self.assertEqual(out_rev["error_category"], "risk_or_empty_response")
        self.assertEqual(out_rev["reason"], "comment_like_rejected_empty_body")
        self.assertEqual(out_rev["human_message"], "接口返回空响应（疑似触发风控或二次校验），点赞未落盘")
        self.assertFalse(out_rev["retryable"])

        # 2. Empty 200 + optimistic DOM STILL active -> NEVER CONFIRMED! Returns UNKNOWN_NEED_AUDIT (exit 6)
        out_act = dr.classify_react_outcome(
            "comment_like", empty_200, [], {"state": "active"}, {"increased": True}, toast_text=""
        )
        self.assertFalse(out_act["ok"])
        self.assertEqual(out_act["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(out_act["exit_code"], dr.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(out_act["error_category"], "risk_or_empty_response")
        self.assertEqual(out_act["reason"], "empty_200_submit_response_unverified")
        self.assertIn("空响应", out_act["human_message"])
        self.assertFalse(out_act["retryable"])

    def test_item2_comment_like_wait_loop_handles_empty_200_before_real_post_and_dom_revert(self):
        aweme_id = "7000000000000000003"
        cid = "7000000000000000201"
        url = f"https://www.douyin.com/video/{aweme_id}"
        find_hit = {
            "found": True,
            "target_comment": {"cid": cid, "author": "测试路人", "text": "评论内容", "dom_idx": 0, "source": "dom_fiber"},
            "item_nonce": "titem_i2",
            "scroll_steps": 0,
            "checked_count": 1,
        }
        loc_ok = {
            "found": True, "source": "comment-item-like-p", "scrolled": False,
            "click_point": {"x": 212.0, "y": 412.0},
            "occlusion": {"ok": True, "inside": True, "in_header": False, "hit_is_login_or_captcha": False},
        }

        def _dom_state(active: bool):
            dom_btn = {
                "active_signal": True if active else None,
                "inactive_signal": None if active else True,
                "svg_fills": ["rgb(254, 44, 85)" if active else "rgba(255, 255, 255, 0.6)"],
                "text": "2490" if active else "2489",
                "fiber_cid": cid,
                "rect": {"x": 200.0, "y": 400.0, "width": 40.0, "height": 24.0},
            }
            return dr.evaluate_comment_like_state(dom_btn, xhr_comment=None, check_xhr=False), dom_btn

        # Case A: Tick 1 gets empty-200 while optimistic DOM is active -> MUST NOT early-break -> Tick 2 gets real status_code=0 POST -> CONFIRMED!
        poll_a = {"ticks": 0, "clicked": False}

        class FakeCDPA:
            def __init__(self, ws_url, role="work", target_id="T_A", **kw):
                self.events = []
                self.target_id = target_id
            def call(self, method, params=None, timeout=15.0):
                return {}
            def bring_to_front(self):
                pass
            def pump_events(self, duration=0.25):
                pass
            def eval_js(self, expr, **kw):
                return url if "location.href" in expr else True
            def call_js_fn(self, fn_decl, args=None, **kw):
                return True
            def human_click(self, x, y):
                poll_a["clicked"] = True
            def close(self):
                pass

        def _collect_a(self_net, cdp, include_unfinished_submit=False):
            if poll_a["clicked"]:
                poll_a["ticks"] += 1
                if poll_a["ticks"] == 1:
                    self_net.submit_responses.append(
                        dr.parse_submit_payload("comment_like", None, 200, raw_body_len=0, raw_body_preview="", method="POST")
                    )
                elif poll_a["ticks"] == 2:
                    self_net.submit_responses.append(
                        dr.parse_submit_payload("comment_like", {"status_code": 0, "status_msg": ""}, 200, raw_body_len=34, raw_body_preview='{"status_code":0}', method="POST")
                    )

        def _read_state_a(cdp, net, btn_nonce, target_cid="", aweme_id="", check_xhr=True):
            return _dom_state(active=poll_a["clicked"])

        t_seq_a = [100.0 + i * 0.25 for i in range(60)]
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "T_A", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
             mock.patch.object(dc, "CDPClient", FakeCDPA), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": url}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "scroll_and_find_comment_item", return_value=find_hit), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}), \
             mock.patch.object(dr, "tag_comment_like_button", return_value="tbtn_a"), \
             mock.patch.object(dr, "read_comment_like_state", side_effect=_read_state_a), \
             mock.patch.object(dr, "prepare_comment_like_button", return_value=loc_ok), \
             mock.patch.object(dr.ReactNetworkCapture, "collect", _collect_a), \
             mock.patch.object(dr.cdpmod, "capture_visible_toast", return_value=""), \
             mock.patch.object(dr.cdpmod, "clear_element_tag", return_value=None), \
             mock.patch.object(dr.time, "time", side_effect=t_seq_a), \
             mock.patch.object(dr.time, "sleep", return_value=None):
            res_a, code_a = dr.run_react(
                "comment_like",
                _make_args("comment_like", target_opt=url, cid=cid, task_id="t-i2-a", send=True),
                db_path=self.db_path, send_env_file=self.env_file,
            )
        self.assertEqual(code_a, dr.EXIT_OK)
        self.assertTrue(res_a["ok"] and res_a["dual_verified"])
        self.assertGreaterEqual(poll_a["ticks"], 2)
        self.assertEqual(da.get_action("t-i2-a", f"{aweme_id}:{cid}", "comment_like", db_path=self.db_path)["status"], da.STATUS_CONFIRMED)

        # Case B: Tick 1 gets empty-200 while optimistic DOM is active (2490), then DOM reverts to inactive (2489) on tick 3 -> FAILED_DEFINITE (exit 4)!
        poll_b = {"ticks": 0, "clicked": False}

        class FakeCDPB(FakeCDPA):
            def human_click(self, x, y):
                poll_b["clicked"] = True

        def _collect_b(self_net, cdp, include_unfinished_submit=False):
            if poll_b["clicked"]:
                poll_b["ticks"] += 1
                if poll_b["ticks"] == 1:
                    self_net.submit_responses.append(
                        dr.parse_submit_payload("comment_like", None, 200, raw_body_len=0, raw_body_preview="", method="POST")
                    )

        def _read_state_b(cdp, net, btn_nonce, target_cid="", aweme_id="", check_xhr=True):
            # Before click: inactive; ticks 1-2: optimistic active (2490); tick >= 3: reverted to inactive (2489)
            return _dom_state(active=(poll_b["clicked"] and poll_b["ticks"] < 3))

        t_seq_b = [200.0 + i * 0.35 for i in range(60)]
        with mock.patch.object(dc, "get_work_tab", return_value={"id": "T_B", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
             mock.patch.object(dc, "CDPClient", FakeCDPB), \
             mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": url}), \
             mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
             mock.patch.object(dc, "detect_page_type", return_value="video"), \
             mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
             mock.patch.object(dc, "scroll_and_find_comment_item", return_value=find_hit), \
             mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}), \
             mock.patch.object(dr, "tag_comment_like_button", return_value="tbtn_b"), \
             mock.patch.object(dr, "read_comment_like_state", side_effect=_read_state_b), \
             mock.patch.object(dr, "prepare_comment_like_button", return_value=loc_ok), \
             mock.patch.object(dr.ReactNetworkCapture, "collect", _collect_b), \
             mock.patch.object(dr.cdpmod, "capture_visible_toast", return_value=""), \
             mock.patch.object(dr.cdpmod, "clear_element_tag", return_value=None), \
             mock.patch.object(dr.time, "time", side_effect=t_seq_b), \
             mock.patch.object(dr.time, "sleep", return_value=None):
            res_b, code_b = dr.run_react(
                "comment_like",
                _make_args("comment_like", target_opt=url, cid=cid, task_id="t-i2-b", send=True),
                db_path=self.db_path, send_env_file=self.env_file,
            )
        self.assertEqual(code_b, dr.EXIT_FAILED_DEFINITE)
        self.assertFalse(res_b["ok"])
        self.assertEqual(res_b["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(res_b["error_category"], "risk_or_empty_response")
        self.assertEqual(res_b["reason"], "comment_like_rejected_empty_body")
        self.assertEqual(res_b["human_message"], "接口返回空响应（疑似触发风控或二次校验），点赞未落盘")
        self.assertFalse(res_b["retryable"])
        self.assertGreaterEqual(poll_b["ticks"], 3)
        self.assertEqual(da.get_action("t-i2-b", f"{aweme_id}:{cid}", "comment_like", db_path=self.db_path)["status"], da.STATUS_FAILED_DEFINITE)

    def test_p0_comment_like_request_param_capture_and_validation(self):
        aweme_id = "7000000000000000003"
        cid = "7000000000000000201"
        net = dr.ReactNetworkCapture("comment_like")
        fake_cdp = mock.MagicMock()
        resp_body = json.dumps({"status_code": 0, "status_msg": "", "log_pb": {"impr_id": "20260101000000MOCK"}})
        fake_cdp.events = [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "req_p0",
                    "type": "XHR",
                    "request": {
                        "method": "POST",
                        "url": f"https://www.douyin.com/aweme/v1/web/comment/digg?cid={cid}&aweme_id={aweme_id}&digg_type=1&channel_id=0",
                        "postData": "",
                    },
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "req_p0",
                    "type": "XHR",
                    "response": {"url": f"https://www.douyin.com/aweme/v1/web/comment/digg?cid={cid}&aweme_id={aweme_id}&digg_type=1", "status": 200},
                },
            },
            {"method": "Network.loadingFinished", "params": {"requestId": "req_p0"}},
        ]
        fake_cdp.call.return_value = {"body": resp_body, "base64Encoded": False}
        net.collect(fake_cdp)

        self.assertEqual(len(net.submit_requests), 1)
        self.assertEqual(net.submit_requests[0]["params"]["cid"], cid)
        self.assertEqual(net.submit_requests[0]["params"]["aweme_id"], aweme_id)
        self.assertEqual(net.submit_requests[0]["params"]["digg_type"], "1")
        self.assertEqual(net.submit_responses[0]["log_pb"]["impr_id"], "20260101000000MOCK")

        # Also parses postData (form-encoded and JSON)
        p_form = dr.extract_submit_request_params("https://www.douyin.com/aweme/v1/web/comment/digg", f"cid={cid}&digg_type=1&aweme_id={aweme_id}")
        self.assertEqual(p_form["cid"], cid)
        self.assertEqual(p_form["digg_type"], "1")
        p_json = dr.extract_submit_request_params("https://www.douyin.com/aweme/v1/web/comment/digg", json.dumps({"cid": cid, "digg_type": 2}))
        self.assertEqual(p_json["digg_type"], "2")

        # Request validation: ok / digg_type=2 (unlike) / cid mismatch / aweme_id mismatch
        self.assertTrue(dr.validate_comment_like_submit_request(net.submit_requests, target_cid=cid, aweme_id=aweme_id)["ok"])
        v_unlike = dr.validate_comment_like_submit_request([{"params": {"cid": cid, "aweme_id": aweme_id, "digg_type": "2"}}], target_cid=cid, aweme_id=aweme_id)
        self.assertFalse(v_unlike["ok"])
        self.assertEqual(v_unlike["reason"], "comment_like_request_digg_type_unlike")
        v_cid = dr.validate_comment_like_submit_request([{"params": {"cid": "7000000000000000999", "aweme_id": aweme_id, "digg_type": "1"}}], target_cid=cid, aweme_id=aweme_id)
        self.assertFalse(v_cid["ok"])
        self.assertIn("cid_mismatch", v_cid["reason"])

        # classify_react_outcome refuses CONFIRMED when request_validation fails even on status_code=0
        ok_res = dr.parse_submit_payload("comment_like", {"status_code": 0}, 200)
        out_bad_req = dr.classify_react_outcome(
            "comment_like", ok_res, [], {"state": "active"}, {"increased": True}, request_validation=v_unlike
        )
        self.assertFalse(out_bad_req["ok"])
        self.assertEqual(out_bad_req["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(out_bad_req["exit_code"], dr.EXIT_FAILED_DEFINITE)
        self.assertEqual(out_bad_req["error_category"], "request_param_mismatch")

    def test_p0_comment_like_never_confirms_dom_flipped_without_xhr(self):
        # comment_like MUST NEVER mark CONFIRMED on optimistic DOM flip without an XHR receipt!
        out_cl = dr.classify_react_outcome("comment_like", None, [], {"state": "active"}, {"increased": True})
        self.assertFalse(out_cl["ok"])
        self.assertEqual(out_cl["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(out_cl["exit_code"], dr.EXIT_UNKNOWN_AUDIT)
        self.assertIn("no_submit_xhr", out_cl["reason"])

    def test_p0_classify_comment_like_persistence_all_three_outcomes(self):
        # 1a. Confirmed via fresh XHR user_digged == 1
        c_xhr = dr.classify_comment_like_persistence({"cid": "7000000000000000201", "user_digged": 1, "digg_count": 363}, None)
        self.assertTrue(c_xhr["ok"])
        self.assertTrue(c_xhr["persistence_verified"])
        self.assertEqual(c_xhr["ledger_status"], da.STATUS_CONFIRMED)
        self.assertEqual(c_xhr["exit_code"], dr.EXIT_OK)

        # 1b. Confirmed via reliable post-reload DOM active when XHR absent
        c_dom = dr.classify_comment_like_persistence(None, {"state": "active", "reliable": True, "count": {"value": 363}})
        self.assertTrue(c_dom["ok"])
        self.assertTrue(c_dom["persistence_verified"])
        self.assertEqual(c_dom["ledger_status"], da.STATUS_CONFIRMED)

        # 2a. Shadow-dropped via fresh XHR user_digged == 0 -> FAILED_DEFINITE (exit 4)
        s_xhr = dr.classify_comment_like_persistence({"cid": "7000000000000000201", "user_digged": 0, "digg_count": 362}, None)
        self.assertFalse(s_xhr["ok"])
        self.assertFalse(s_xhr["persistence_verified"])
        self.assertEqual(s_xhr["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(s_xhr["exit_code"], dr.EXIT_FAILED_DEFINITE)
        self.assertEqual(s_xhr["error_category"], "risk_shadow_drop")
        self.assertEqual(s_xhr["reason"], "comment_like_shadow_dropped_after_status_0")
        self.assertIn("静默丢弃", s_xhr["human_message"])
        self.assertFalse(s_xhr["retryable"])

        # 2b. Shadow-dropped via reliable post-reload DOM inactive -> FAILED_DEFINITE (exit 4)
        s_dom = dr.classify_comment_like_persistence(None, {"state": "inactive", "reliable": True, "count": {"value": 362}})
        self.assertFalse(s_dom["ok"])
        self.assertFalse(s_dom["persistence_verified"])
        self.assertEqual(s_dom["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(s_dom["exit_code"], dr.EXIT_FAILED_DEFINITE)
        self.assertEqual(s_dom["error_category"], "risk_shadow_drop")

        # 3. Inconclusive (not found after reload / unclear DOM) -> UNKNOWN_NEED_AUDIT (exit 6)
        inc = dr.classify_comment_like_persistence(None, None, found_comment=False, reload_error="comment_item_not_found")
        self.assertFalse(inc["ok"])
        self.assertIsNone(inc["persistence_verified"])
        self.assertEqual(inc["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(inc["exit_code"], dr.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(inc["reason"], "comment_like_persist_check_inconclusive")

    def test_p0_run_comment_like_persistence_confirmed_shadow_drop_inconclusive_and_cli(self):
        # Verify CLI flags (--verify-persist default True, --no-verify-persist False, mutually exclusive)
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd", required=True)
        dr.register_react_subparsers(sub)
        p_def = parser.parse_args(["comment-like", "7000000000000000003", "--cid", "7000000000000000201"])
        self.assertTrue(p_def.verify_persist)
        p_no = parser.parse_args(["comment-like", "7000000000000000003", "--cid", "7000000000000000201", "--no-verify-persist"])
        self.assertFalse(p_no.verify_persist)
        with self.assertRaises(SystemExit):
            parser.parse_args(["comment-like", "7000000000000000003", "--cid", "7000000000000000201", "--verify-persist", "--no-verify-persist"])

        aweme_id = "7000000000000000003"
        cid = "7000000000000000201"
        url = f"https://www.douyin.com/video/{aweme_id}"

        def _run_case(task_id: str, reload_xhr_ud, reload_found: bool = True, verify_persist: bool = True):
            st = {"clicked": False, "reloaded": False}

            class FakeCDPPersist:
                def __init__(self, ws_url, role="work", target_id="T_P", **kw):
                    self.events = []
                    self.target_id = target_id
                def call(self, method, params=None, timeout=15.0):
                    if method == "Page.reload":
                        st["reloaded"] = True
                    return {}
                def bring_to_front(self):
                    pass
                def pump_events(self, duration=0.25):
                    pass
                def eval_js(self, expr, **kw):
                    return url if "location.href" in expr else True
                def call_js_fn(self, fn_decl, args=None, **kw):
                    return True
                def human_click(self, x, y):
                    st["clicked"] = True
                def close(self):
                    pass

            def _collect_p(self_net, cdp, include_unfinished_submit=False):
                if st["reloaded"]:
                    if reload_xhr_ud is not None and not self_net.comment_lists:
                        self_net.comment_lists.append({
                            "status_code": 0,
                            "comments": [{"cid": cid, "aweme_id": aweme_id, "user_digged": reload_xhr_ud, "digg_count": 363 if reload_xhr_ud == 1 else 362, "user": {"nickname": "测试用户"}, "text": "测试评论"}],
                        })
                elif st["clicked"] and not self_net.submit_responses:
                    self_net.submit_requests.append({
                        "request_id": "r_p0", "method": "POST", "url": "/aweme/v1/web/comment/digg",
                        "params": {"cid": cid, "aweme_id": aweme_id, "digg_type": "1"},
                    })
                    self_net.submit_responses.append(
                        dr.parse_submit_payload("comment_like", {"status_code": 0, "log_pb": {"impr_id": "MOCK"}}, 200, raw_body_len=40)
                    )

            def _read_cl_p(cdp, net, btn_nonce, target_cid="", aweme_id="", check_xhr=True):
                act = st["clicked"] and not st["reloaded"]
                dom_btn = {
                    "active_signal": True if act else None,
                    "inactive_signal": None if act else True,
                    "svg_fills": ["rgb(254, 44, 85)" if act else "rgba(255, 255, 255, 0.6)"],
                    "text": "363" if act else "362",
                    "fiber_cid": cid,
                    "rect": {"x": 200.0, "y": 400.0, "width": 40.0, "height": 24.0},
                }
                return dr.evaluate_comment_like_state(dom_btn, xhr_comment=None, check_xhr=False), dom_btn

            def _find_p(cdp, net, aweme_id="", query="", budget=None, page_type=""):
                if st["reloaded"] and not reload_found:
                    return {"found": False, "timed_out": False, "reason": "comment_item_not_found"}
                return {
                    "found": True,
                    "target_comment": {"cid": cid, "author": "测试用户", "text": "测试评论", "dom_idx": 0, "source": "dom_fiber"},
                    "item_nonce": "titem_p0",
                    "scroll_steps": 0,
                    "checked_count": 1,
                }

            loc_ok = {
                "found": True, "source": "comment-item-like-p", "scrolled": False,
                "click_point": {"x": 212.0, "y": 412.0},
                "occlusion": {"ok": True, "inside": True, "in_header": False, "hit_is_login_or_captcha": False},
            }
            with mock.patch.object(dc, "get_work_tab", return_value={"id": "T_P", "url": "about:blank", "webSocketDebuggerUrl": "ws://fake"}), \
                 mock.patch.object(dc, "CDPClient", FakeCDPPersist), \
                 mock.patch.object(dc, "check_safety", return_value={"has_login_cookie": True, "captcha_detected": False, "login_expired": False, "unavailable": False, "url": url}), \
                 mock.patch.object(dc, "read_and_stop_playback", return_value={"actions": [], "after": {"all_media_paused": True}}), \
                 mock.patch.object(dc, "detect_page_type", return_value="video"), \
                 mock.patch.object(dc, "expand_comment_section", return_value={"action": "video_comment_section"}), \
                 mock.patch.object(dc, "scroll_and_find_comment_item", side_effect=_find_p), \
                 mock.patch.object(dc, "park_work_and_refocus_chat", return_value={"parked": True, "closed_extra_tabs": 0, "chat_refocused": True}), \
                 mock.patch.object(dr, "tag_comment_like_button", return_value="tbtn_p0"), \
                 mock.patch.object(dr, "read_comment_like_state", side_effect=_read_cl_p), \
                 mock.patch.object(dr, "prepare_comment_like_button", return_value=loc_ok), \
                 mock.patch.object(dr.ReactNetworkCapture, "collect", _collect_p), \
                 mock.patch.object(dr.cdpmod, "capture_visible_toast", return_value=""), \
                 mock.patch.object(dr.cdpmod, "clear_element_tag", return_value=None), \
                 mock.patch.object(dr.time, "sleep", return_value=None):
                res, code = dr.run_react(
                    "comment_like",
                    _make_args("comment_like", target_opt=url, cid=cid, task_id=task_id, send=True, verify_persist=verify_persist),
                    db_path=self.db_path, send_env_file=self.env_file,
                )
            return res, code, st

        # Case 1: Reload fresh XHR user_digged=1 -> CONFIRMED (exit 0)
        res1, code1, st1 = _run_case("t-p0-ok", reload_xhr_ud=1)
        self.assertTrue(st1["reloaded"])
        self.assertEqual(code1, dr.EXIT_OK)
        self.assertTrue(res1["ok"] and res1["persistence_verified"])
        self.assertEqual(da.get_action("t-p0-ok", f"{aweme_id}:{cid}", "comment_like", db_path=self.db_path)["status"], da.STATUS_CONFIRMED)

        # Case 2: Server shadow-drop (initial status_code=0, reload fresh XHR user_digged=0) -> FAILED_DEFINITE (exit 4)!
        res2, code2, st2 = _run_case("t-p0-drop", reload_xhr_ud=0)
        self.assertTrue(st2["reloaded"])
        self.assertEqual(code2, dr.EXIT_FAILED_DEFINITE)
        self.assertFalse(res2["ok"])
        self.assertFalse(res2["persistence_verified"])
        self.assertEqual(res2["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(res2["error_category"], "risk_shadow_drop")
        self.assertEqual(res2["reason"], "comment_like_shadow_dropped_after_status_0")
        self.assertIn("静默丢弃", res2["human_message"])
        self.assertEqual(da.get_action("t-p0-drop", f"{aweme_id}:{cid}", "comment_like", db_path=self.db_path)["status"], da.STATUS_FAILED_DEFINITE)

        # Case 3: Reload inconclusive (comment not found after reload, no XHR) -> UNKNOWN_NEED_AUDIT (exit 6)
        res3, code3, st3 = _run_case("t-p0-inc", reload_xhr_ud=None, reload_found=False)
        self.assertTrue(st3["reloaded"])
        self.assertEqual(code3, dr.EXIT_UNKNOWN_AUDIT)
        self.assertFalse(res3["ok"])
        self.assertIsNone(res3["persistence_verified"])
        self.assertEqual(res3["reason"], "comment_like_persist_check_inconclusive")
        self.assertEqual(da.get_action("t-p0-inc", f"{aweme_id}:{cid}", "comment_like", db_path=self.db_path)["status"], da.STATUS_UNKNOWN_NEED_AUDIT)

        # Case 4: --no-verify-persist skips reload and confirms immediately on status_code=0
        res4, code4, st4 = _run_case("t-p0-skip", reload_xhr_ud=0, verify_persist=False)
        self.assertFalse(st4["reloaded"])
        self.assertEqual(code4, dr.EXIT_OK)
        self.assertTrue(res4["ok"])
        self.assertTrue(res4["persistence_check"]["skipped"])


if __name__ == "__main__":
    unittest.main()
