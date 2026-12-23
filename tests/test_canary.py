#!/usr/bin/env python3
"""
tests/test_canary.py — Offline tests for read-only canary probe and PII-gated fixture export.

Verifies:
  - Tiered health status aggregation: `healthy` (exit 0), `degraded` (exit 0), `broken` (exit 4 / 3).
  - End-to-end `run_canary` across `core`, `chat`, `work`, `all` with zero `Runtime.enable` calls
    and mandatory `work` Tab parking in `finally` even on failure.
  - Live Deviation 8: canary NEVER uses `/hot` `hot/search/list` `group_id` as a video `aweme_id`,
    extracting real non-live videos from `tab/feed` or `/hot` `/video/7...` links instead.
  - `--dump-sanitized-fixture` scrubs PII, remaps real 19-digit IDs into
    `7000000000000000001..7000000000000009999`, and blocks dirty exports via `PiiGateError`.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from douyin_bot.adapters.douyin.endpoints import (
    parse_aweme_detail,
    parse_hot_search_list,
)
from douyin_bot.adapters.douyin.evidence import (
    arbitrate_chat_send,
    arbitrate_work_react_state,
)
from douyin_bot.features.canary.runner import (
    CanaryCheckResult,
    dump_canary_fixtures,
    evaluate_canary_status,
    extract_video_ids_from_hrefs,
    run_canary,
)
from douyin_bot.runtime.diag import PiiGateError, export_sanitized_fixture, scan_text_for_pii
from douyin_bot.runtime.io_contract import (
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_OK,
)

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"


class FakeCDPClient:
    """Minimal fake CDPClient asserting zero Runtime.enable and routing call_js_file + NetworkTap."""

    def __init__(self, role: str, responses: Dict[str, Any], xhr_events: Optional[List[Dict[str, Any]]] = None, xhr_bodies: Optional[Dict[str, str]] = None) -> None:
        self.role = role
        self.target_id = f"target_{role}"
        self.responses = responses
        self.events: List[Dict[str, Any]] = []
        self._xhr_events_queue = list(xhr_events or [])
        self._xhr_bodies = dict(xhr_bodies or {})
        self.methods_called: List[str] = []
        self.navigated_urls: List[str] = []
        self.brought_to_front = False
        self.closed = False

    def bring_to_front(self) -> None:
        self.brought_to_front = True

    def call(self, method: str, params: Any = None, timeout: float = 15.0) -> Dict[str, Any]:
        if method == "Runtime.enable":
            raise AssertionError("FORBIDDEN: Runtime.enable must NEVER be called!")
        self.methods_called.append(method)
        if method == "Network.getCookies":
            return {"cookies": [{"name": "sessionid", "value": "ok_cookie"}]}
        if method == "Network.getResponseBody":
            rid = (params or {}).get("requestId", "")
            return {"body": self._xhr_bodies.get(rid, ""), "base64Encoded": False}
        return {}

    def navigate(self, url: str, timeout: float = 15.0) -> Dict[str, Any]:
        self.navigated_urls.append(url)
        # Emit queued XHR events matching the navigated page
        for ev in list(self._xhr_events_queue):
            if ev.get("_for_prefix") and not url.startswith(ev["_for_prefix"]):
                continue
            self.events.append({k: v for k, v in ev.items() if k != "_for_prefix"})
        return {}

    def pump_events(self, duration: float = 0.25) -> None:
        return None

    def drain_events(self) -> List[Dict[str, Any]]:
        batch = list(self.events)
        self.events.clear()
        return batch

    def call_js_file(self, js_name: str, args: Any = None, **kwargs: Any) -> Any:
        key = f"{js_name}:{(args or {}).get('action') or (args or {}).get('kind') or ''}"
        if key in self.responses:
            val = self.responses[key]
            return val(args) if callable(val) else val
        if js_name in self.responses:
            val = self.responses[js_name]
            return val(args) if callable(val) else val
        return {}

    def close(self) -> None:
        self.closed = True


class TestCanaryStatusAndRun(unittest.TestCase):
    def test_evaluate_canary_status_tiers(self) -> None:
        st, rc, warns = evaluate_canary_status([
            CanaryCheckResult("a", "chat", "required", "pass"),
            CanaryCheckResult("b", "chat", "degraded", "pass"),
        ])
        self.assertEqual((st, rc, warns), ("healthy", EXIT_OK, []))

        st2, rc2, warns2 = evaluate_canary_status([
            CanaryCheckResult("a", "chat", "required", "pass"),
            CanaryCheckResult("b", "chat", "degraded", "degraded", degraded_via="dom_fallback"),
        ])
        self.assertEqual((st2, rc2), ("degraded", EXIT_OK))
        self.assertEqual(len(warns2), 1)

        st3, rc3, _ = evaluate_canary_status([
            CanaryCheckResult("a", "chat", "required", "fail", "missing"),
        ])
        self.assertEqual((st3, rc3), ("broken", EXIT_FAILED_DEFINITE))

        st4, rc4, _ = evaluate_canary_status([
            CanaryCheckResult("a", "chat", "required", "fail", "captcha"),
        ], safety_hit=True)
        self.assertEqual((st4, rc4), ("broken", EXIT_CAPTCHA_OR_AUTH))

    def test_extract_video_ids_from_hrefs_ignores_non_video_links(self) -> None:
        ids = extract_video_ids_from_hrefs([
            "https://www.douyin.com/hot",
            "https://www.douyin.com/search/abc",
            "https://www.douyin.com/video/7000000000000000010?previous_page=hot",
            "/video/7000000000000000010",
            "/video/7000000000000000011",
        ])
        self.assertEqual(ids, ["7000000000000000010", "7000000000000000011"])

    def test_run_canary_all_healthy_zero_runtime_enable_and_parks_work(self) -> None:
        hot_body = (FIXTURES_DIR / "xhr_hot_search_list.json").read_text(encoding="utf-8")
        feed_body = (FIXTURES_DIR / "xhr_tab_feed.json").read_text(encoding="utf-8")
        detail_body = (FIXTURES_DIR / "xhr_aweme_detail.json").read_text(encoding="utf-8")

        chat_cdp = FakeCDPClient(
            "chat",
            responses={
                "safety.js:safety": {"captcha_detected": False, "visible_login_modal": False},
                "chat_probe.js:inbox": {
                    "ok": True,
                    "anchor_count": 2,
                    "conversations": [{"name": "RealPeerNickname", "unread": "1"}],
                },
                "fiber_reader.js:conversation": {
                    "ok": True,
                    "found": True,
                    "depth": 1,
                    "data": {"biz_type": 1, "is_muted": False, "unread_count": 1},
                },
                "composer.js:probe": {"ok": True, "found": True, "engine": "slate", "selector": '[data-slate-editor="true"]'},
                "chat_probe.js:snapshot_baseline": {"ok": True, "degraded": False, "total_boxes": 5, "is_column_reverse": True},
            },
        )
        work_cdp = FakeCDPClient(
            "work",
            responses={
                "safety.js:safety": {"captcha_detected": False, "visible_login_modal": False, "unavailable": False},
                "locator.js:measure_header": {"exists": True, "header_bottom": 56.0, "safe_top": 68.0},
                "locator.js:locate": {"ok": True, "found": True},
                "media_probe.js:probe": {
                    "any_playing": False,
                    "autoplay_exists": True,
                    "autoplay_e2e_state": "video-player-no-auto-play",
                    "autoplay_on": False,
                },
                "media_probe.js:detail_bar": {
                    "ok": True,
                    "state_candidates": [{"e2e_state": "video-player-no-digged", "visible": False}],
                    "detail_bar": {
                        "exists": True,
                        "aweme_id_attr": "7000000000000000001",
                        "matched_via": "detail_scoped_svg_viewbox",
                        "matched_item": {"idx": 0, "visible": True},
                    },
                },
                "composer.js:probe": {"ok": False, "found": False, "mounted": False, "needs_lazy_wake_click": True},
            },
            xhr_events=[
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_hot",
                        "type": "XHR",
                        "response": {"url": "https://www-hj.douyin.com/aweme/v1/web/hot/search/list/", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_hot"},
                },
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_feed",
                        "type": "XHR",
                        "response": {"url": "https://www.douyin.com/aweme/v1/web/tab/feed/", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_feed"},
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_detail",
                        "type": "XHR",
                        "response": {"url": "https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=7000000000000000002", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_detail"},
                },
            ],
            xhr_bodies={
                "req_hot": hot_body,
                "req_feed": feed_body,
                "req_detail": detail_body,
            },
        )

        parked: List[str] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            res = run_canary(
                suite="all",
                dump_sanitized_fixture=tmpdir,
                connect_chat_fn=lambda: chat_cdp,
                connect_work_fn=lambda: work_cdp,
                park_work_fn=lambda cdp, tid: parked.append(tid),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "healthy")
            self.assertEqual(res["exit_code"], EXIT_OK)
            self.assertEqual(parked, ["target_work"])
            self.assertTrue(chat_cdp.closed)
            self.assertTrue(work_cdp.closed)
            self.assertNotIn("Runtime.enable", chat_cdp.methods_called)
            self.assertNotIn("Runtime.enable", work_cdp.methods_called)
            # Live Deviation 8: work Tab MUST navigate to non-live feed video (0002), NEVER hot group_id (0901) or live (0999)!
            self.assertIn("https://www.douyin.com/video/7000000000000000002", work_cdp.navigated_urls)
            self.assertFalse(any("7000000000000000901" in u for u in work_cdp.navigated_urls))
            self.assertFalse(any("7000000000000000999" in u for u in work_cdp.navigated_urls))

            # Verify dumped fixtures pass PII gate and scrubbed conversation name
            self.assertGreaterEqual(len(res["dumped_fixtures"]), 3)
            for item in res["dumped_fixtures"]:
                p = Path(item["path"])
                self.assertTrue(p.is_file())
                content = p.read_text(encoding="utf-8")
                self.assertEqual(scan_text_for_pii(content, label=p.name), [])
                self.assertNotIn("RealPeerNickname", content)

    def test_pii_sanitization_remaps_real_19_digit_ids_and_blocks_dirty_export(self) -> None:
        raw_id_1 = "741234" + "5678901234567"
        raw_id_2 = "749876" + "5432109876543"
        raw_ip = ".".join(["100", "64", "12", "34"])
        raw_home = "/Users/" + "realperson"
        raw_snapshot = {
            "work_detail": {
                "aweme_id": raw_id_1,
                "nickname": "PrivateNick",
                "sec_uid": "MS4wLjABAAAA_REAL_SECRET",
                "desc": f"host {raw_ip} path {raw_home}/file.txt id {raw_id_1}",
            }
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            dumped = dump_canary_fixtures(raw_snapshot, tmpdir)
            self.assertEqual(len(dumped), 1)
            out_file = Path(dumped[0]["path"])
            text = out_file.read_text(encoding="utf-8")
            self.assertEqual(scan_text_for_pii(text, label=out_file.name), [])
            self.assertNotIn(raw_id_1, text)
            self.assertIn("7000000000000000001", text)
            self.assertNotIn("PrivateNick", text)
            self.assertNotIn(raw_ip, text)
            self.assertNotIn(raw_home, text)

            # Direct dirty export with skip_sanitize=True MUST raise PiiGateError and never touch disk
            blocked_path = Path(tmpdir) / "blocked.json"
            with self.assertRaises(PiiGateError):
                export_sanitized_fixture(
                    {"aweme_id": raw_id_2},
                    blocked_path,
                    skip_sanitize=True,
                )
            self.assertFalse(blocked_path.exists())

    def test_run_canary_discovers_sample_video_from_hot_dom_href_without_tab_feed(self) -> None:
        """When tab/feed XHR is absent, canary falls back to 0x0 /hot DOM a[href*='/video/'] via locator.js."""
        hot_body = (FIXTURES_DIR / "xhr_hot_search_list.json").read_text(encoding="utf-8")
        detail_body = (FIXTURES_DIR / "xhr_aweme_detail.json").read_text(encoding="utf-8")
        seen_locator_args: List[Dict[str, Any]] = []

        def _handle_locate(args: Dict[str, Any]) -> Dict[str, Any]:
            seen_locator_args.append(dict(args or {}))
            if any("/video/" in s for s in (args or {}).get("selectors", [])):
                return {
                    "ok": True,
                    "found": True,
                    "candidates": [
                        {"href": "/video/7000000000000000015", "visible": False},
                    ],
                }
            return {"ok": True, "found": True}

        work_cdp = FakeCDPClient(
            "work",
            responses={
                "safety.js:safety": {"captcha_detected": False, "visible_login_modal": False, "unavailable": False},
                "locator.js:measure_header": {"exists": True, "header_bottom": 56.0, "safe_top": 68.0},
                "locator.js:locate": _handle_locate,
                "media_probe.js:probe": {
                    "any_playing": False,
                    "autoplay_exists": True,
                    "autoplay_e2e_state": "video-player-no-auto-play",
                    "autoplay_on": False,
                },
                "media_probe.js:detail_bar": {
                    "ok": True,
                    "state_candidates": [{"e2e_state": "video-player-no-digged", "visible": False}],
                    "detail_bar": {
                        "exists": True,
                        "aweme_id_attr": "7000000000000000015",
                        "matched_via": "detail_scoped_svg_viewbox",
                        "matched_item": {"idx": 0, "visible": True},
                    },
                },
                "composer.js:probe": {"ok": False, "found": False, "mounted": False, "needs_lazy_wake_click": True},
            },
            xhr_events=[
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_hot",
                        "type": "XHR",
                        "response": {"url": "https://www-hj.douyin.com/aweme/v1/web/hot/search/list/", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_hot"},
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_detail",
                        "type": "XHR",
                        "response": {"url": "https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=7000000000000000015", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_detail"},
                },
            ],
            xhr_bodies={"req_hot": hot_body, "req_detail": detail_body},
        )
        parked: List[str] = []
        res = run_canary(
            suite="work",
            connect_work_fn=lambda: work_cdp,
            park_work_fn=lambda cdp, tid: parked.append(tid),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "healthy")
        self.assertIn("https://www.douyin.com/video/7000000000000000015", work_cdp.navigated_urls)
        self.assertFalse(any("7000000000000000901" in u for u in work_cdp.navigated_urls))
        self.assertTrue(any(a.get("include_hidden") is True for a in seen_locator_args))
        self.assertTrue(work_cdp.brought_to_front)
        self.assertEqual(parked, ["target_work"])

    def test_sanitize_captured_snapshot_deeply_scrubs_chat_messages_and_keys(self) -> None:
        """Live #31 hardening: title, text, desc, sender_dom, avatar_alt, sender_id, conversation_id, tail_msg_key."""
        raw_chat_msgs = {
            "chat_messages": {
                "ok": True,
                "title": "RealFriendDisplayName",
                "baseline_tail_msg_key": "text:私聊敏感正文内容:12",
                "tail_msg_key": "text:私聊敏感正文内容:12",
                "tail_msg": {
                    "text": "这是一条真实私聊正文",
                    "sender_dom": "RealGroupSender",
                    "avatar_alt": "RealAvatarAlt",
                    "sender_id": "9876543210",
                    "conversation_id": "0:1:11111111:22222222",
                    "parsed_content": {
                        "text": "嵌套私聊正文",
                        "content_name": "RealSharedAuthor",
                        "content_title": "真实转发视频标题",
                    },
                },
            }
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            dumped = dump_canary_fixtures(raw_chat_msgs, tmpdir)
            self.assertEqual(len(dumped), 1)
            out_file = Path(dumped[0]["path"])
            text = out_file.read_text(encoding="utf-8")
            data = json.loads(text)
            for forbidden in (
                "RealFriendDisplayName",
                "私聊敏感正文内容",
                "这是一条真实私聊正文",
                "RealGroupSender",
                "RealAvatarAlt",
                "9876543210",
                "0:1:11111111:22222222",
                "嵌套私聊正文",
                "RealSharedAuthor",
                "真实转发视频标题",
            ):
                self.assertNotIn(forbidden, text)
            self.assertEqual(data["title"], "SampleConversation")
            self.assertEqual(data["tail_msg"]["text"], "[sanitized text]")
            self.assertEqual(data["tail_msg"]["sender_dom"], "SamplePeer")
            self.assertEqual(data["baseline_tail_msg_key"], "7000000000000009001")
            self.assertEqual(scan_text_for_pii(text, label=out_file.name), [])

    def test_run_canary_waits_for_delayed_hot_video_and_work_hydration(self) -> None:
        """Delayed Pi 5 hydration: hot video link appears on poll 2; autoplay & comment_list appear on poll 2."""
        hot_body = (FIXTURES_DIR / "xhr_hot_search_list.json").read_text(encoding="utf-8")
        detail_body = (FIXTURES_DIR / "xhr_aweme_detail.json").read_text(encoding="utf-8")
        counters = {"hot_loc": 0, "media_probe": 0, "comment_loc": 0}

        def _handle_locate(args: Dict[str, Any]) -> Dict[str, Any]:
            sels = (args or {}).get("selectors") or []
            if any("/video/" in s for s in sels):
                counters["hot_loc"] += 1
                if counters["hot_loc"] >= 2:
                    return {"ok": True, "found": True, "candidates": [{"href": "/video/7000000000000000022"}]}
                return {"ok": False, "found": False, "candidates": []}
            counters["comment_loc"] += 1
            return {"ok": counters["comment_loc"] >= 2, "found": counters["comment_loc"] >= 2}

        def _handle_media_probe(args: Dict[str, Any]) -> Dict[str, Any]:
            counters["media_probe"] += 1
            return {
                "any_playing": False,
                "autoplay_exists": counters["media_probe"] >= 2,
                "autoplay_e2e_state": "video-player-no-auto-play" if counters["media_probe"] >= 2 else None,
                "autoplay_on": False,
            }

        work_cdp = FakeCDPClient(
            "work",
            responses={
                "safety.js:safety": {"captcha_detected": False, "visible_login_modal": False, "unavailable": False},
                "locator.js:measure_header": {"exists": True, "header_bottom": 56.0, "safe_top": 68.0},
                "locator.js:locate": _handle_locate,
                "media_probe.js:probe": _handle_media_probe,
                "media_probe.js:detail_bar": {
                    "ok": True,
                    "state_candidates": [{"e2e_state": "video-player-no-digged", "visible": False}],
                    "detail_bar": {
                        "exists": True,
                        "aweme_id_attr": "7000000000000000022",
                        "matched_via": "detail_scoped_svg_viewbox",
                        "matched_item": {"idx": 0, "visible": True},
                    },
                },
                "composer.js:probe": {"ok": False, "found": False, "mounted": False, "needs_lazy_wake_click": True},
            },
            xhr_events=[
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_hot",
                        "type": "XHR",
                        "response": {"url": "https://www-hj.douyin.com/aweme/v1/web/hot/search/list/", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/hot",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_hot"},
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": "req_detail",
                        "type": "XHR",
                        "response": {"url": "https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=7000000000000000022", "status": 200},
                    },
                },
                {
                    "_for_prefix": "https://www.douyin.com/video/",
                    "method": "Network.loadingFinished",
                    "params": {"requestId": "req_detail"},
                },
            ],
            xhr_bodies={"req_hot": hot_body, "req_detail": detail_body},
        )
        res = run_canary(
            suite="work",
            connect_work_fn=lambda: work_cdp,
            park_work_fn=lambda cdp, tid: None,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "healthy")
        self.assertGreaterEqual(counters["hot_loc"], 2)
        self.assertGreaterEqual(counters["media_probe"], 2)
        self.assertGreaterEqual(counters["comment_loc"], 2)
        self.assertIn("https://www.douyin.com/video/7000000000000000022", work_cdp.navigated_urls)

    def test_live_pi5_sanitized_fixtures_regression_contracts(self) -> None:
        """Verify all 5 live Pi 5 canary fixtures pass PII hygiene and protocol/evidence/canary contracts."""
        live_names = (
            "live_canary_chat_inbox.json",
            "live_canary_chat_messages.json",
            "live_canary_hot_search_list.json",
            "live_canary_work_aweme_detail.json",
            "live_canary_work_detail_bar.json",
        )
        loaded: Dict[str, Any] = {}
        for name in live_names:
            fp = FIXTURES_DIR / name
            self.assertTrue(fp.is_file(), f"Missing live fixture: {name}")
            raw_text = fp.read_text(encoding="utf-8")
            self.assertEqual(scan_text_for_pii(raw_text, label=name), [])
            # Ensure zero signed CDN query tokens or raw sec_uids leaked
            self.assertNotIn("x-expires=", raw_text)
            self.assertNotIn("x-signature=", raw_text)
            loaded[name] = json.loads(raw_text)

        # 1. Live /chat inbox fixture: data-e2e+fiber, streak heat_days=147 strictly separated from unread
        inbox = loaded["live_canary_chat_inbox.json"]
        self.assertTrue(inbox["ok"])
        self.assertFalse(inbox["degraded"])
        self.assertEqual(inbox["anchor_count"], 10)
        self.assertEqual(inbox["conversations"][1]["heat_days"], 147)
        self.assertEqual(inbox["conversations"][1]["unread"], "")
        self.assertTrue(inbox["conversations"][1]["is_group"])

        # 2. Live /chat messages fixture: column-reverse, flight_status=4 delivered, arbitrates text send CONFIRMED
        chat_msgs = loaded["live_canary_chat_messages.json"]
        self.assertTrue(chat_msgs["is_column_reverse"])
        self.assertEqual(chat_msgs["tail_msg"]["flight_status"], 4)
        self.assertTrue(chat_msgs["tail_msg"]["is_delivered"])
        self.assertGreater(chat_msgs["tail_msg"]["content_center_ratio"], 0.5)
        pre_baseline = {
            "baseline_tail_msg_key": "7000000000000000000",
            "baseline_self_count": 3,
            "baseline_error_icon_count": 0,
        }
        send_verdict = arbitrate_chat_send(
            "text",
            pre_baseline,
            chat_msgs,
            composer_cleared=True,
        )
        self.assertTrue(send_verdict["verified"])
        self.assertEqual(send_verdict["ledger_status"], "CONFIRMED")
        self.assertEqual(send_verdict["exit_code"], EXIT_OK)

        # 3. Live /hot fixture: handles pinned item with position=None/group_id=None + ranked items without aweme_id
        hot_parsed = parse_hot_search_list(loaded["live_canary_hot_search_list.json"], limit=10)
        self.assertTrue(hot_parsed["ok"])
        self.assertEqual(len(hot_parsed["items"]), 3)
        self.assertEqual(hot_parsed["items"][0]["hot_group_id"], "")
        self.assertEqual(hot_parsed["items"][1]["hot_group_id"], "7000000000000000007")
        self.assertNotIn("aweme_id", hot_parsed["items"][1])

        # 4. Live /video detail + detail_bar fixtures: 0x0 hidden player-digg + visible detail-video-info Lottie bar
        detail_parsed = parse_aweme_detail(loaded["live_canary_work_aweme_detail.json"])
        self.assertIsNotNone(detail_parsed)
        assert detail_parsed is not None
        self.assertEqual(detail_parsed["aweme_id"], "7000000000000000069")
        self.assertEqual(detail_parsed["kind"], "video")
        self.assertEqual(detail_parsed["duration_ms"], 64667)

        detail_bar_snap = loaded["live_canary_work_detail_bar.json"]
        self.assertFalse(detail_bar_snap["state_candidates"][0]["visible"])
        self.assertEqual(detail_bar_snap["detail_bar"]["matched_via"], "detail_scoped_svg_viewbox")
        self.assertTrue(detail_bar_snap["detail_bar"]["matched_item"]["visible"])

        arb = arbitrate_work_react_state(
            "like",
            anchor=detail_bar_snap["state_candidates"][0],
            detail_xhr=detail_parsed,
            fiber_aweme=detail_bar_snap["detail_bar"]["fiber_aweme"],
        )
        self.assertTrue(arb["reliable"])
        self.assertEqual(arb["state"], "inactive")
        self.assertEqual(arb["winning_tier"], "A")
        self.assertEqual(arb["degraded_warnings"], [])


if __name__ == "__main__":
    unittest.main()
