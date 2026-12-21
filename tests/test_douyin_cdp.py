#!/opt/seestars/venv/bin/python
"""Offline unit tests for douyin_cdp.py (zero network, zero browser writes)."""
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import douyin_cdp as cdpmod


class TestDouyinCdpPure(unittest.TestCase):
    def test_compute_scroll_steps_conserves_exact_sum(self):
        for total in (12, -18, 120, -180, 420, -480, 750, -1200):
            steps = cdpmod.compute_scroll_steps(total)
            self.assertEqual(sum(steps), total)
            if abs(total) >= 30:
                self.assertGreaterEqual(len(steps), 3)
                self.assertLessEqual(len(steps), 6)
            for s in steps:
                self.assertEqual(s > 0, total > 0)
        self.assertEqual(cdpmod.compute_scroll_steps(0), [])

    def test_strict_occlusion_flags_rejects_ancestor_only(self):
        # Self or descendant passes
        r1 = cdpmod.evaluate_occlusion_flags(True, False, False, False, False)
        self.assertTrue(r1["ok"])
        r2 = cdpmod.evaluate_occlusion_flags(False, True, False, False, False)
        self.assertTrue(r2["ok"])
        # Explicit allowed immediate parent passes
        r3 = cdpmod.evaluate_occlusion_flags(False, False, True, False, False)
        self.assertTrue(r3["ok"])
        # Arbitrary ancestor / overlay (all 3 false) MUST fail
        r4 = cdpmod.evaluate_occlusion_flags(False, False, False, False, False)
        self.assertFalse(r4["ok"])
        self.assertFalse(r4["inside"])
        # Header or login/captcha overrides inside
        r5 = cdpmod.evaluate_occlusion_flags(True, False, False, True, False)
        self.assertFalse(r5["ok"])
        r6 = cdpmod.evaluate_occlusion_flags(False, False, False, False, True)
        self.assertFalse(r6["ok"])

    def test_header_compensation_delta(self):
        self.assertEqual(cdpmod.compute_header_compensation_delta(120.0, 68.0, 24.0), 0.0)
        # Element top=30, headerBottom=68, margin=24 => safe_y=92 => delta=-62
        self.assertEqual(cdpmod.compute_header_compensation_delta(30.0, 68.0, 24.0), -62.0)

    def test_sanitize_surrogates(self):
        bad = {"msg": "hello\ud83dworld", "arr": ["ok", "x\udc00y"]}
        clean = cdpmod.sanitize_surrogates(bad)
        clean["msg"].encode("utf-8")
        clean["arr"][1].encode("utf-8")

    def test_is_chat_url_and_extract_aweme_id(self):
        self.assertTrue(cdpmod.is_chat_url("https://www.douyin.com/chat"))
        self.assertTrue(cdpmod.is_chat_url("https://www.douyin.com/chat?foo=1"))
        self.assertFalse(cdpmod.is_chat_url("https://www.douyin.com/video/7000000000000000001"))
        self.assertEqual(
            cdpmod.extract_aweme_id("https://www.douyin.com/note/7000000000000000002"),
            "7000000000000000002",
        )
        self.assertEqual(
            cdpmod.extract_aweme_id("https://www.douyin.com/user/self?modal_id=7000000000000000001"),
            "7000000000000000001",
        )

    def test_human_scroll_dispatches_multi_step_and_verifies_delta(self):
        fake = MagicMock()
        fake.eval_js.side_effect = [
            {"px": 900, "py": 400, "top": 0, "max_top": 1200, "container": "comment-list", "vid": "", "url": "https://www.douyin.com/video/1"},
            {"px": 900, "py": 400, "top": 420, "max_top": 1200, "container": "comment-list", "vid": "", "url": "https://www.douyin.com/video/1"},
        ]
        res = cdpmod.human_scroll(fake, 420, target_selector="[data-e2e='comment-list']")
        self.assertTrue(res["ok"])
        self.assertTrue(res["moved"])
        self.assertEqual(res["scroll_delta"], 420)
        self.assertEqual(sum(res["steps"]), 420)
        self.assertGreaterEqual(len(res["steps"]), 3)
        wheel_calls = [
            c for c in fake.call.call_args_list
            if c.args and c.args[0] == "Input.dispatchMouseEvent" and c.args[1].get("type") == "mouseWheel"
        ]
        self.assertEqual(len(wheel_calls), len(res["steps"]))
        self.assertEqual(sum(c.args[1]["deltaY"] for c in wheel_calls), 420)


if __name__ == "__main__":
    unittest.main()
