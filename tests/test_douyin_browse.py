#!/opt/seestars/venv/bin/python
"""Offline unit tests for douyin_browse.py (feed/profile/search/engage)."""
import argparse
import sys
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import douyin_browse as dbrowse
import douyin_cdp as cdpmod


class TestDouyinBrowsePure(unittest.TestCase):
    def test_normalize_profile_url(self):
        self.assertEqual(dbrowse.normalize_profile_url("self"), "https://www.douyin.com/user/self")
        self.assertEqual(dbrowse.normalize_profile_url("MS4wLjAB_abc"), "https://www.douyin.com/user/MS4wLjAB_abc")
        self.assertEqual(dbrowse.normalize_profile_url("/user/self"), "https://www.douyin.com/user/self")
        with self.assertRaises(ValueError):
            dbrowse.normalize_profile_url("https://www.douyin.com/chat")

    def test_extract_works_from_post_and_search_payloads(self):
        post_pl = [{
            "aweme_list": [
                {
                    "aweme_id": "7000000000000000001",
                    "aweme_type": 0,
                    "desc": "示例博主B测试视频",
                    "is_top": True,
                    "user_digged": 1,
                    "collect_stat": 0,
                    "author": {"nickname": "测试作者"},
                    "statistics": {"digg_count": 11000, "comment_count": 236, "collect_count": 1500},
                },
                {
                    "aweme_id": "7000000000000000002",
                    "aweme_type": 68,
                    "desc": "示例图文",
                    "images": [{"uri": "a"}],
                    "author": {"nickname": "示例博主A"},
                    "statistics": {"digg_count": 500},
                },
            ]
        }]
        works = dbrowse.extract_works_from_post_payloads(post_pl, limit=5)
        self.assertEqual(len(works), 2)
        self.assertEqual(works[0]["type"], "video")
        self.assertTrue(works[0]["is_top"])
        self.assertTrue(works[0]["is_liked"])
        self.assertFalse(works[0]["is_collected"])
        self.assertEqual(works[1]["type"], "note")
        self.assertEqual(works[1]["url"], "https://www.douyin.com/note/7000000000000000002")

        search_pl = [{"data": [{"aweme_info": post_pl[0]["aweme_list"][0]}]}]
        sworks = dbrowse.extract_works_from_search_payloads(search_pl, limit=5)
        self.assertEqual(len(sworks), 1)
        self.assertEqual(sworks[0]["aweme_id"], "7000000000000000001")

    def test_is_feed_item_live(self):
        self.assertTrue(dbrowse.is_feed_item_live({"has_live_el": True, "live_hint_text": ""}))
        self.assertTrue(dbrowse.is_feed_item_live({"has_live_el": False, "live_hint_text": "CCTV6 点击进入直播间"}))
        self.assertFalse(dbrowse.is_feed_item_live({"has_live_el": False, "live_hint_text": "正常短视频标题"}))

    def test_engage_single_load_and_captcha_abort(self):
        # 1. Clean single-load combo (like -> favorite -> comment): verifies reuse_if_loaded=True on steps 2 & 3!
        react_calls = []
        comment_calls = []
        def fake_react(act, ns):
            react_calls.append((act, ns.reuse_if_loaded, ns.no_park))
            return {"ok": True, "status": "would_click"}, 0
        def fake_comment(ns):
            comment_calls.append((ns.reuse_if_loaded, ns.no_park))
            return {"ok": True, "dry_run": True}, 0

        args = argparse.Namespace(
            target="7000000000000000001",
            like=True, favorite=True, comment="好棒的剪辑",
            task_id="t1", type="auto", dedupe="any", author="示例账号",
            audit_retry=False, max_attempts=2, screenshot="none",
            reuse_if_loaded=False, no_park=False, send=False, dry_run=True,
        )
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=fake_react), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=fake_comment), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res, code = dbrowse.run_engage(args)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(react_calls, [("like", False, True), ("favorite", True, True)])
        self.assertEqual(comment_calls, [(True, False)])

        # 2. Captcha on step 1 MUST abort steps 2 & 3 immediately
        react_calls.clear()
        comment_calls.clear()
        def fake_react_cap(act, ns):
            react_calls.append(act)
            return {"ok": False, "error": "captcha_detected"}, cdpmod.EXIT_CAPTCHA_OR_AUTH
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=fake_react_cap), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=fake_comment), \
             mock.patch.object(dbrowse.cdpmod, "get_work_tab", side_effect=RuntimeError("mock")), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res2, code2 = dbrowse.run_engage(args)
        self.assertEqual(code2, cdpmod.EXIT_CAPTCHA_OR_AUTH)
        self.assertEqual(react_calls, ["like"])
        self.assertEqual(comment_calls, [])
        self.assertEqual(res2["aborted_reason"], "like_captcha_or_auth")


if __name__ == "__main__":
    unittest.main()
