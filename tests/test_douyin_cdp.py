#!/opt/seestars/venv/bin/python
"""Offline unit tests for douyin_cdp.py and douyin_actions.py (zero network, zero browser writes)."""
import contextlib
import gc
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import douyin_actions as da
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
        # Ensure human_scroll skips 0x0 hidden DOM copies (e.g. duplicate [data-e2e="comment-list"] on /note/)
        probe_js = fake.eval_js.call_args_list[0].args[0]
        self.assertIn("document.querySelectorAll(", probe_js)
        self.assertIn("r.width > 20 && r.height > 20", probe_js)


class TestDouyinErrorTranslator(unittest.TestCase):
    def test_3002123_permission_denied(self):
        res = cdpmod.translate_douyin_error(3002123)
        self.assertEqual(res["error_code"], 3002123)
        self.assertEqual(res["error_category"], "permission_denied")
        self.assertEqual(res["human_message"], "作者限制评论（仅好友/部分用户可评或该作品已限制评论）")
        self.assertFalse(res["retryable"])
        self.assertFalse(res["pause_for_human"])
        self.assertEqual(res["toast_text"], "")

        res_str = cdpmod.translate_douyin_error("3002123", toast_text="作者限制评论")
        self.assertEqual(res_str["error_code"], 3002123)
        self.assertEqual(res_str["error_category"], "permission_denied")
        self.assertEqual(res_str["toast_text"], "作者限制评论")

    def test_all_known_mapped_codes(self):
        expected = {
            "permission_denied": (3002123, 3002122, 3002124, 3002039, 2149),
            "content_blocked": (3002043, 3002044, 3002050),
            "blocked_by_user": (2053, 2150, 2151),
            "target_missing": (3002001, 3002002),
            "rate_limited": (2032, 2154, 2155, 2166, 3002057, 3002060, 3009007, 3009008),
            "auth_required": (8, 9, 2002, 2003, 2145, 2146, 3001, 3002, 10008, 10009),
        }
        for category, codes in expected.items():
            for code in codes:
                self.assertIn(code, cdpmod.DOUYIN_ERROR_MAP)
                res = cdpmod.translate_douyin_error(code)
                self.assertEqual(res["error_code"], code)
                self.assertEqual(res["error_category"], category)
                self.assertFalse(res["retryable"])
                self.assertEqual(res["pause_for_human"], category == "auth_required")
                self.assertTrue(len(res["human_message"]) > 0)

    def test_captcha_and_auth_heuristics(self):
        r_cap = cdpmod.translate_douyin_error(999001, status_msg="请完成安全验证")
        self.assertEqual(r_cap["error_category"], "captcha_required")
        self.assertTrue(r_cap["pause_for_human"])
        self.assertFalse(r_cap["retryable"])

        r_toast_cap = cdpmod.translate_douyin_error(None, toast_text="向右拖动滑块完成验证")
        self.assertEqual(r_toast_cap["error_code"], None)
        self.assertEqual(r_toast_cap["error_category"], "captcha_required")
        self.assertTrue(r_toast_cap["pause_for_human"])

        r_auth = cdpmod.translate_douyin_error(999002, status_msg="请先登录账号")
        self.assertEqual(r_auth["error_category"], "auth_required")
        self.assertTrue(r_auth["pause_for_human"])

        # Mapped non-auth code accompanied by explicit captcha prompt escalates to pause_for_human
        r_escalated = cdpmod.translate_douyin_error(2154, status_msg="操作频繁，请完成安全验证")
        self.assertEqual(r_escalated["error_category"], "captcha_required")
        self.assertTrue(r_escalated["pause_for_human"])

    def test_heuristics_for_rate_limit_permission_privacy_content_missing(self):
        cases = [
            ("操作太频繁，请稍后再试", "rate_limited"),
            ("作者已关闭评论功能", "permission_denied"),
            ("由于对方隐私设置，当前无法互动", "blocked_by_user"),
            ("评论包含敏感词，无法发布", "content_blocked"),
            ("该作品已被删除", "target_missing"),
        ]
        for text, expected_cat in cases:
            res = cdpmod.translate_douyin_error(999123, toast_text=text)
            self.assertEqual(res["error_category"], expected_cat, msg=text)
            self.assertFalse(res["retryable"])
            self.assertFalse(res["pause_for_human"])
            self.assertEqual(res["toast_text"], text)

    def test_unknown_code_fallbacks_and_edge_inputs(self):
        r_toast = cdpmod.translate_douyin_error(987654, status_msg="raw err", toast_text="网络开小差了")
        self.assertEqual(r_toast["error_code"], 987654)
        self.assertEqual(r_toast["error_category"], "unknown")
        self.assertEqual(r_toast["human_message"], "网络开小差了")
        self.assertEqual(r_toast["toast_text"], "网络开小差了")

        r_msg = cdpmod.translate_douyin_error(987654, status_msg="custom server rejection")
        self.assertEqual(r_msg["error_category"], "unknown")
        self.assertEqual(r_msg["human_message"], "custom server rejection")

        r_empty = cdpmod.translate_douyin_error(987654, action="comment")
        self.assertEqual(r_empty["error_category"], "unknown")
        self.assertIn("987654", r_empty["human_message"])
        self.assertIn("comment", r_empty["human_message"])

        r_bad = cdpmod.translate_douyin_error(True, status_msg="bad\ud83dtext")
        self.assertIsNone(r_bad["error_code"])
        r_bad["human_message"].encode("utf-8")


class TestCaptureVisibleToast(unittest.TestCase):
    def test_captures_and_sanitizes_toast(self):
        fake = MagicMock()
        fake.eval_js.return_value = "  作者限制\ud83d评论  "
        toast = cdpmod.capture_visible_toast(fake)
        toast.encode("utf-8")
        self.assertTrue(toast.startswith("作者限制"))
        self.assertTrue(toast.endswith("评论"))

    def test_non_throwing_on_none_or_exception(self):
        self.assertEqual(cdpmod.capture_visible_toast(None), "")
        fake = MagicMock()
        fake.eval_js.side_effect = RuntimeError("target closed")
        self.assertEqual(cdpmod.capture_visible_toast(fake), "")

    def test_ignores_non_string_eval_return(self):
        fake = MagicMock()
        for val in (True, 123, {"text": "x"}, ["a"], MagicMock()):
            fake.eval_js.return_value = val
            self.assertEqual(cdpmod.capture_visible_toast(fake), "")


class TestEmitHeartbeat(unittest.TestCase):
    def test_writes_stderr_only_and_keeps_stdout_empty(self):
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            cdpmod.emit_heartbeat("loading_comments", 5.24, "page=2", enabled=True)
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(err_buf.getvalue(), "[douyin-ctl] 5.2s loading_comments page=2\n")

    def test_disabled_or_empty_detail(self):
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            cdpmod.emit_heartbeat("skipped", 1.0, "ignored", enabled=False)
            cdpmod.emit_heartbeat("hydrate", 1.0, "", enabled=True)
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(err_buf.getvalue(), "[douyin-ctl] 1.0s hydrate\n")


class TestEnsureChatTab(unittest.TestCase):
    def test_existing_chat_tab_hydrated(self):
        existing = {
            "id": "chat-tab-1",
            "url": "https://www.douyin.com/chat",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/chat-tab-1",
        }
        fake_cdp = MagicMock()
        fake_cdp.eval_js.return_value = {
            "ready_state": "complete",
            "url": "https://www.douyin.com/chat",
            "is_chat_path": True,
            "layout_ready": True,
            "safety_hit": False,
        }
        with patch.object(cdpmod, "list_page_tabs", return_value=[existing]), \
             patch.object(cdpmod, "_create_tab") as mock_create, \
             patch.object(cdpmod, "CDPClient", return_value=fake_cdp):
            res = cdpmod.ensure_chat_tab(wait_hydrated=True, timeout=2.0, poll_interval=0.01)

        mock_create.assert_not_called()
        fake_cdp.close.assert_called_once()
        self.assertTrue(res["ok"])
        self.assertFalse(res["created"])
        self.assertTrue(res["hydrated"])
        self.assertEqual(res["target_id"], "chat-tab-1")
        self.assertEqual(res["url"], "https://www.douyin.com/chat")
        self.assertIsInstance(res["ms"], float)

    def test_missing_chat_tab_created_and_polls_until_hydrated(self):
        work_only = [{"id": "work-1", "url": "about:blank", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/work-1"}]
        new_tab = {
            "id": "chat-tab-new",
            "url": "https://www.douyin.com/chat",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/chat-tab-new",
        }
        fake_cdp = MagicMock()
        fake_cdp.eval_js.side_effect = [
            {"ready_state": "loading", "url": "https://www.douyin.com/chat", "is_chat_path": True, "layout_ready": False, "safety_hit": False},
            RuntimeError("Execution context was destroyed"),
            {"ready_state": "complete", "url": "https://www.douyin.com/chat", "is_chat_path": True, "layout_ready": True, "safety_hit": False},
        ]
        with patch.object(cdpmod, "list_page_tabs", return_value=work_only), \
             patch.object(cdpmod, "_create_tab", return_value=new_tab) as mock_create, \
             patch.object(cdpmod, "CDPClient", return_value=fake_cdp):
            res = cdpmod.ensure_chat_tab(wait_hydrated=True, timeout=3.0, poll_interval=0.01)

        mock_create.assert_called_once_with(cdpmod.CHAT_URL)
        self.assertEqual(fake_cdp.eval_js.call_count, 3)
        fake_cdp.close.assert_called_once()
        self.assertTrue(res["ok"])
        self.assertTrue(res["created"])
        self.assertTrue(res["hydrated"])
        self.assertEqual(res["target_id"], "chat-tab-new")

    def test_safety_hit_exits_early(self):
        existing = {
            "id": "chat-tab-2",
            "url": "https://www.douyin.com/chat",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/chat-tab-2",
        }
        fake_cdp = MagicMock()
        fake_cdp.eval_js.return_value = {
            "ready_state": "complete",
            "url": "https://www.douyin.com/chat",
            "is_chat_path": True,
            "layout_ready": False,
            "safety_hit": True,
        }
        with patch.object(cdpmod, "list_page_tabs", return_value=[existing]), \
             patch.object(cdpmod, "CDPClient", return_value=fake_cdp):
            res = cdpmod.ensure_chat_tab(wait_hydrated=True, timeout=5.0, poll_interval=0.01)

        self.assertEqual(fake_cdp.eval_js.call_count, 1)
        self.assertTrue(res["ok"])
        self.assertFalse(res["hydrated"])
        self.assertTrue(res["safety_hit"])

    def test_wait_hydrated_false_skips_cdp(self):
        existing = {
            "id": "chat-tab-3",
            "url": "https://www.douyin.com/chat",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/chat-tab-3",
        }
        with patch.object(cdpmod, "list_page_tabs", return_value=[existing]), \
             patch.object(cdpmod, "CDPClient") as mock_cdp_cls:
            res = cdpmod.ensure_chat_tab(wait_hydrated=False)

        mock_cdp_cls.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertFalse(res["created"])
        self.assertFalse(res["hydrated"])
        self.assertEqual(res["target_id"], "chat-tab-3")

    def test_network_enable_params_and_probe_short_circuit(self):
        self.assertEqual(
            cdpmod.NETWORK_ENABLE_PARAMS,
            {
                "maxTotalBufferSize": 8 * 1024 * 1024,
                "maxResourceBufferSize": 2 * 1024 * 1024,
            },
        )
        existing = {
            "id": "chat-tab-sc",
            "url": "https://www.douyin.com/chat",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/chat-tab-sc",
        }
        fake_cdp = MagicMock()
        fake_cdp.eval_js.return_value = {
            "ready_state": "complete",
            "url": "https://www.douyin.com/chat",
            "is_chat_path": True,
            "layout_ready": True,
            "safety_hit": False,
        }
        with patch.object(cdpmod, "list_page_tabs", return_value=[existing]), \
             patch.object(cdpmod, "CDPClient", return_value=fake_cdp):
            res = cdpmod.ensure_chat_tab(wait_hydrated=True, timeout=1.0, poll_interval=0.01)

        self.assertTrue(res["hydrated"])
        probe_js = fake_cdp.eval_js.call_args.args[0]
        self.assertIn("let layoutReady = Boolean(hasMsgList || hasComposer || hasConvContainer);", probe_js)
        self.assertIn("if (!layoutReady)", probe_js)
        self.assertLess(probe_js.index("if (!layoutReady)"), probe_js.index("querySelectorAll('div,li')"))


class TestCheckSafetyBug6(unittest.TestCase):
    def test_cookie_transient_empty_retries_once_and_succeeds(self):
        fake = MagicMock()
        fake.call.side_effect = [
            {"cookies": []},
            {"cookies": [{"name": "sessionid"}]},
        ]
        fake.eval_js.return_value = {
            "url": "https://www.douyin.com/search/python?type=user",
            "title": "python - 抖音搜索",
            "hasCaptchaText": False,
            "visibleCaptchaBoxes": 0,
            "visibleLoginModal": False,
            "loginBlocking": False,
            "unavailable": False,
        }
        with patch.object(cdpmod.time, "sleep") as mock_sleep:
            res = cdpmod.check_safety(fake, cookie_retry_delay=0.4)

        self.assertEqual(fake.call.call_count, 2)
        mock_sleep.assert_called_once_with(0.4)
        self.assertTrue(res["has_login_cookie"])
        self.assertFalse(res["login_expired"])
        self.assertFalse(res["visible_login_modal"])

    def test_cookie_persistently_empty_flags_login_expired_after_retry(self):
        fake = MagicMock()
        fake.call.side_effect = [
            {"cookies": []},
            {"cookies": [{"name": "ttwid"}]},
        ]
        fake.eval_js.return_value = {
            "url": "https://www.douyin.com/search/python?type=user",
            "title": "抖音",
            "hasCaptchaText": False,
            "visibleCaptchaBoxes": 0,
            "visibleLoginModal": False,
            "loginBlocking": False,
            "unavailable": False,
        }
        with patch.object(cdpmod.time, "sleep") as mock_sleep:
            res = cdpmod.check_safety(fake, cookie_retry_delay=0.4)

        self.assertEqual(fake.call.call_count, 2)
        mock_sleep.assert_called_once_with(0.4)
        self.assertFalse(res["has_login_cookie"])
        self.assertTrue(res["login_expired"])

    def test_background_text_without_visible_modal_does_not_expire_when_cookie_present(self):
        fake = MagicMock()
        fake.call.return_value = {"cookies": [{"name": "sessionid_ss"}]}
        fake.eval_js.return_value = {
            "url": "https://www.douyin.com/search/python?type=user",
            "title": "python - 抖音搜索",
            "hasCaptchaText": False,
            "visibleCaptchaBoxes": 0,
            "visibleLoginModal": False,
            "loginBlocking": True,  # stale/non-modal flag must not override visibleLoginModal=False
            "unavailable": False,
        }
        res = cdpmod.check_safety(fake, cookie_retry_delay=0.0)
        self.assertTrue(res["has_login_cookie"])
        self.assertFalse(res["login_expired"])
        self.assertFalse(res["visible_login_modal"])
        # Confirm JS probe checks visible modal/dialog overlay rather than raw body text
        js_expr = fake.eval_js.call_args.args[0]
        self.assertIn('[role="dialog"]', js_expr)
        self.assertIn("elementFromPoint", js_expr)
        self.assertNotIn("(/扫码登录|验证码登录|登录后免费畅享/.test(body))", js_expr)

    def test_visible_blocking_login_modal_triggers_login_expired(self):
        fake = MagicMock()
        fake.call.return_value = {"cookies": [{"name": "sessionid"}]}
        fake.eval_js.return_value = {
            "url": "https://www.douyin.com/search/python?type=user",
            "title": "抖音",
            "hasCaptchaText": False,
            "visibleCaptchaBoxes": 0,
            "visibleLoginModal": True,
            "loginBlocking": True,
            "unavailable": False,
        }
        res = cdpmod.check_safety(fake, cookie_retry_delay=0.0)
        self.assertTrue(res["has_login_cookie"])
        self.assertTrue(res["visible_login_modal"])
        self.assertTrue(res["login_expired"])


class TestDouyinActionsCleanClose(unittest.TestCase):
    def test_actions_selftest_emits_zero_resource_warnings(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "state.db"
            with warnings.catch_warnings():
                warnings.simplefilter("error", ResourceWarning)
                res = da.run_self_test(db_path=db_path)
                gc.collect()
            self.assertTrue(res["ok"])
            self.assertEqual(res["remaining_test_rows"], 0)


class TestWatchdogAndLockWrapper(unittest.TestCase):
    BIN_DIR = Path(__file__).resolve().parent.parent / "bin"

    def _write_stub(self, stub_dir: Path, name: str, body: str) -> None:
        p = stub_dir / name
        p.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)

    def test_watchdog_passes_numeric_busy_exit_75(self):
        script = (self.BIN_DIR / "seestars-watchdog.sh").read_text(encoding="utf-8")
        self.assertIn("--busy-exit 75 --owner watchdog-chat", script)
        self.assertIn("--busy-exit 75 --owner watchdog-park", script)
        # Ensure no bare `--busy-exit --<flag>` invocation remains anywhere
        self.assertIsNone(re.search(r"--busy-exit\s+--", script))

    def test_run_with_lock_wait_timeout_emits_json_stdout_and_exits_75(self):
        lock_script = self.BIN_DIR / "run-with-lock.sh"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            lockfile = tmp / "patrol.lock"
            metafile = tmp / "patrol.lock.meta"
            metafile.write_text('{"pid":99999,"owner":"patrol-10m"}\n', encoding="utf-8")
            stub_dir = tmp / "stubs"
            stub_dir.mkdir()
            self._write_stub(stub_dir, "flock", "exit 1")

            env = os.environ.copy()
            env["SEESTARS_LOCKFILE"] = str(lockfile)
            env["PATH"] = f"{stub_dir}:{env.get('PATH', '')}"

            proc = subprocess.run(
                ["bash", str(lock_script), "--wait", "2", "--owner", "feed-test", "--", "true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 75)
            self.assertIn("[seestars-lock]", proc.stderr)
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1)
            payload = json.loads(lines[0])
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "lock_wait_timeout")
            self.assertEqual(payload["exit_code"], 75)
            self.assertEqual(payload["owner"], "feed-test")
            self.assertEqual(payload["wait_sec"], 2)
            self.assertIn("patrol-10m", payload["holder"])

    def test_run_with_lock_nonblock_busy_exit_75_emits_json_stdout(self):
        lock_script = self.BIN_DIR / "run-with-lock.sh"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            lockfile = tmp / "patrol.lock"
            stub_dir = tmp / "stubs"
            stub_dir.mkdir()
            self._write_stub(stub_dir, "flock", "exit 1")

            env = os.environ.copy()
            env["SEESTARS_LOCKFILE"] = str(lockfile)
            env["PATH"] = f"{stub_dir}:{env.get('PATH', '')}"

            proc = subprocess.run(
                ["bash", str(lock_script), "--busy-exit", "75", "--owner", "watchdog-chat", "--", "true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 75)
            self.assertIn("[seestars-lock]", proc.stderr)
            payload = json.loads(proc.stdout.strip())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "lock_busy")
            self.assertEqual(payload["exit_code"], 75)
            self.assertEqual(payload["owner"], "watchdog-chat")

    def test_run_with_lock_command_timeout_124_emits_json_stdout(self):
        lock_script = self.BIN_DIR / "run-with-lock.sh"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            lockfile = tmp / "patrol.lock"
            stub_dir = tmp / "stubs"
            stub_dir.mkdir()
            self._write_stub(stub_dir, "flock", "exit 0")
            self._write_stub(stub_dir, "timeout", "exit 124")

            env = os.environ.copy()
            env["SEESTARS_LOCKFILE"] = str(lockfile)
            env["PATH"] = f"{stub_dir}:{env.get('PATH', '')}"

            proc = subprocess.run(
                ["bash", str(lock_script), "--wait", "5", "--timeout", "10", "--owner", "feed-hung", "--", "true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 124)
            self.assertIn("[seestars-lock]", proc.stderr)
            payload = json.loads(proc.stdout.strip())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "command_timeout")
            self.assertEqual(payload["exit_code"], 124)
            self.assertEqual(payload["owner"], "feed-hung")
            self.assertEqual(payload["timeout_sec"], 10)


if __name__ == "__main__":
    unittest.main()
