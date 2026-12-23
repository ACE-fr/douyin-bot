#!/usr/bin/env python3
"""Comprehensive offline unit tests for douyin_read.py (zero network, zero browser writes)."""
from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import douyin_cdp as cdpmod
import douyin_read as dread


class FakeClock:
    """Deterministic controllable clock for timeout & heartbeat tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> float:
        self.now += delta
        return self.now


class TestUrlAndAutoDetect(unittest.TestCase):
    def test_extract_aweme_id_variants(self):
        self.assertEqual(dread.extract_aweme_id("7000000000000000001"), "7000000000000000001")
        self.assertEqual(
            dread.extract_aweme_id("https://www.douyin.com/video/7000000000000000001"),
            "7000000000000000001",
        )
        self.assertEqual(
            dread.extract_aweme_id("https://www.douyin.com/note/7000000000000000002?foo=1"),
            "7000000000000000002",
        )
        self.assertEqual(
            dread.extract_aweme_id("https://www.douyin.com/slides/7000000000000000003"),
            "7000000000000000003",
        )
        self.assertEqual(
            dread.extract_aweme_id("https://www.douyin.com/article/7000000000000000004"),
            "7000000000000000004",
        )
        self.assertEqual(
            dread.extract_aweme_id("https://www.douyin.com/user/self?modal_id=7000000000000000005"),
            "7000000000000000005",
        )
        self.assertEqual(
            dread.extract_aweme_id("https://www.douyin.com/discover?item_id=7000000000000000006"),
            "7000000000000000006",
        )
        self.assertIsNone(dread.extract_aweme_id("https://v.douyin.com/iShortLink/"))
        self.assertIsNone(dread.extract_aweme_id(""))

    def test_infer_url_kind(self):
        self.assertEqual(dread.infer_url_kind("https://www.douyin.com/article/7000000000000000004"), "article")
        self.assertEqual(dread.infer_url_kind("https://www.douyin.com/note/7000000000000000002"), "note")
        self.assertEqual(dread.infer_url_kind("https://www.douyin.com/slides/7000000000000000003"), "note")
        self.assertEqual(dread.infer_url_kind("https://www.douyin.com/video/7000000000000000001"), "video")
        self.assertIsNone(dread.infer_url_kind("https://www.douyin.com/user/self?modal_id=7000000000000000005"))
        self.assertIsNone(dread.infer_url_kind("https://v.douyin.com/iTest/"))

    def test_resolve_target_normalization_and_guards(self):
        self.assertEqual(
            dread.resolve_target("7000000000000000001", "auto"),
            ("https://www.douyin.com/video/7000000000000000001", "7000000000000000001"),
        )
        self.assertEqual(
            dread.resolve_target("7000000000000000002", "note"),
            ("https://www.douyin.com/note/7000000000000000002", "7000000000000000002"),
        )
        self.assertEqual(
            dread.resolve_target("7000000000000000004", "article"),
            ("https://www.douyin.com/article/7000000000000000004", "7000000000000000004"),
        )
        # Auto preserves explicit /article/ and /note/ URLs
        self.assertEqual(
            dread.resolve_target("https://www.douyin.com/article/7000000000000000004", "auto"),
            ("https://www.douyin.com/article/7000000000000000004", "7000000000000000004"),
        )
        self.assertEqual(
            dread.resolve_target("https://www.douyin.com/note/7000000000000000002", "auto"),
            ("https://www.douyin.com/note/7000000000000000002", "7000000000000000002"),
        )
        # modal_id canonicalizes to /video/<id> in auto mode
        self.assertEqual(
            dread.resolve_target("https://www.douyin.com/user/MS4wLjAB_demo?modal_id=7000000000000000005", "auto"),
            ("https://www.douyin.com/video/7000000000000000005", "7000000000000000005"),
        )
        # Short link preserved untouched for redirect resolution
        self.assertEqual(
            dread.resolve_target("https://v.douyin.com/iShortDemo/", "auto"),
            ("https://v.douyin.com/iShortDemo/", None),
        )
        # Guards
        with self.assertRaises(ValueError):
            dread.resolve_target("https://www.douyin.com/chat", "auto")
        with self.assertRaises(ValueError):
            dread.resolve_target("https://www.douyin.com/chat?foo=1", "note")
        with self.assertRaises(ValueError):
            dread.resolve_target("https://example.com/video/7000000000000000001", "auto")
        with self.assertRaises(ValueError):
            dread.resolve_target("not_a_valid_id", "auto")

    def test_classify_work_type_all_signals(self):
        # 1. URL redirects win immediately
        self.assertEqual(
            dread.classify_work_type("https://www.douyin.com/article/7000000000000000004"),
            ("article", "url_article"),
        )
        self.assertEqual(
            dread.classify_work_type("https://www.douyin.com/note/7000000000000000002"),
            ("note", "url_note"),
        )
        self.assertEqual(
            dread.classify_work_type("https://www.douyin.com/slides/7000000000000000003"),
            ("note", "url_note"),
        )
        # 2. XHR aweme_detail signals
        self.assertEqual(
            dread.classify_work_type(
                "https://www.douyin.com/video/7000000000000000002",
                detail_obj={"aweme_type": 68, "images": [{"uri": "a"}]},
            ),
            ("note", "xhr_aweme_type_68"),
        )
        self.assertEqual(
            dread.classify_work_type(
                "https://www.douyin.com/video/7000000000000000004",
                detail_obj={"aweme_type": 163, "video": {"duration": 12000}, "article_info": {"article_title": "长文标题"}},
                dom_probe={"has_video_ready": True, "has_article_dom": False},
            ),
            ("article", "xhr_article"),
        )
        # Live gotcha: /article/ page with BGM <video> element MUST still classify as 'article'
        self.assertEqual(
            dread.classify_work_type(
                "https://www.douyin.com/article/7000000000000000004",
                detail_obj={"aweme_type": 0, "video": {"duration": 12000}},
                dom_probe={"has_video_ready": True, "has_article_dom": True},
            ),
            ("article", "url_article"),
        )
        self.assertEqual(
            dread.classify_work_type(
                "https://www.douyin.com/video/7000000000000000001",
                detail_obj={"aweme_type": 0, "video": {"duration": 15000}},
            ),
            ("video", "xhr_aweme_type_0"),
        )
        # 3. DOM signals
        self.assertEqual(
            dread.classify_work_type(
                "https://www.douyin.com/video/7000000000000000004",
                dom_probe={"has_article_dom": True, "has_carousel_counter": False},
            ),
            ("article", "dom_article"),
        )
        self.assertEqual(
            dread.classify_work_type(
                "https://www.douyin.com/video/7000000000000000002",
                dom_probe={"has_note_detail": True},
            ),
            ("note", "dom_note"),
        )
        self.assertEqual(
            dread.classify_work_type(
                "https://www.douyin.com/video/7000000000000000001",
                dom_probe={"has_video_ready": True},
            ),
            ("video", "dom_video"),
        )
        # 4. Pending when not yet hydrated
        self.assertEqual(
            dread.classify_work_type("https://www.douyin.com/video/7000000000000000001", None, {}),
            (None, "pending"),
        )


class TestArticleExtraction(unittest.TestCase):
    def test_sanitize_article_text_strips_noise_surrogates_and_duplicates(self):
        raw_paras = [
            "长文标题",
            "示例作者",
            "发布时间：2026-01-01 12:00",
            "IP属地：上海",
            "第一段正文内容\u200b，包含\ud83d孤立代理字符。",
            "展开",
            "第一段正文内容，包含\ud83d孤立代理字符。",
            "第二段核心分析，逻辑清晰且信息完整。",
            "相关推荐",
            "分享",
            "评论",
        ]
        text, paras = dread.sanitize_article_text(
            paragraphs=raw_paras,
            title="长文标题",
            author="示例作者",
        )
        # Encodes cleanly to UTF-8 (no surrogates)
        text.encode("utf-8")
        self.assertEqual(len(paras), 2)
        self.assertIn("第一段正文内容", paras[0])
        self.assertNotIn("\u200b", paras[0])
        self.assertEqual(paras[1], "第二段核心分析，逻辑清晰且信息完整。")
        self.assertNotIn("相关推荐", text)
        self.assertNotIn("发布时间", text)

    def test_extract_article_from_detail_live_aweme_type_163_markdown_and_fe_data(self):
        detail = {
            "aweme_id": "7000000000000000010",
            "aweme_type": 163,
            "create_time": 1700000000,
            "author": {"nickname": "示例作者", "sec_uid": "MS4wLjAB_author"},
            "article_info": {
                "article_title": "长文实时协议测试",
                "article_id": "7000000000000000099",
                "read_time": "3分钟",
                "article_content": json.dumps({
                    "long_article_abstract": "这是一段文章摘要。",
                    "markdown": "## 第一节\n\n这是**加粗**的正文第一段。\n\n![插图](https://p3-sign.douyinpic.com/md_img.jpeg)\n\n> 引用段落内容，详见 [参考链接](https://example.com/doc)。",
                }, ensure_ascii=False),
                "fe_data": json.dumps({
                    "read_time": "3分钟",
                    "read_time_second": 180,
                    "head_poster_list": {"url_list": ["https://p3-sign.douyinpic.com/poster.jpeg"]},
                    "image_list": [
                        {"url_list": ["https://p3-sign.douyinpic.com/img1.jpeg"], "width": 1080, "height": 720},
                        "https://p3-sign.douyinpic.com/img2.jpeg",
                    ],
                }, ensure_ascii=False),
            },
        }
        parsed = dread.extract_article_from_detail(detail)
        self.assertEqual(parsed["title"], "长文实时协议测试")
        self.assertEqual(parsed["author"], "示例作者")
        self.assertEqual(parsed["read_time"], "3分钟")
        self.assertEqual(parsed["abstract"], "这是一段文章摘要。")
        self.assertIn("这是加粗的正文第一段。", parsed["paragraphs"])
        self.assertIn("第一节", parsed["paragraphs"])
        self.assertIn("引用段落内容，详见 参考链接。", parsed["paragraphs"])
        urls = [im["url"] for im in parsed["inline_images"]]
        self.assertEqual(
            urls,
            [
                "https://p3-sign.douyinpic.com/poster.jpeg",
                "https://p3-sign.douyinpic.com/img1.jpeg",
                "https://p3-sign.douyinpic.com/img2.jpeg",
                "https://p3-sign.douyinpic.com/md_img.jpeg",
            ],
        )

    def test_extract_article_from_detail_json_blocks(self):
        detail = {
            "aweme_id": "7000000000000000010",
            "create_time": 1700000000,
            "author": {"nickname": "示例作者", "sec_uid": "MS4wLjAB_author"},
            "article_info": {
                "article_title": "深度长文测试",
                "article_content": json.dumps({
                    "blocks": [
                        {"text": "引言段落内容。"},
                        {"text": "正文第二段落内容。"},
                    ]
                }, ensure_ascii=False),
                "images": [
                    {"url_list": ["https://p3-sign.douyinpic.com/img1.jpeg"], "width": 1080, "height": 720},
                ],
            },
        }
        parsed = dread.extract_article_from_detail(detail)
        self.assertEqual(parsed["title"], "深度长文测试")
        self.assertEqual(parsed["author"], "示例作者")
        self.assertEqual(parsed["paragraphs"], ["引言段落内容。", "正文第二段落内容。"])
        self.assertEqual(len(parsed["inline_images"]), 1)
        self.assertEqual(parsed["inline_images"][0]["natural_size"], [1080, 720])

    def test_merge_article_data_prefers_richer_and_dedupes_images(self):
        dom_data = {
            "title": "DOM 标题",
            "author": "示例作者",
            "publish_time": "发布时间：2026-05-01",
            "paragraphs": ["第一段较长正文内容，来自实时渲染 DOM。", "第二段补充说明。"],
            "inline_images": [
                {"index": 1, "url": "https://cdn.example.com/1.jpg", "alt": "图一", "natural_size": [800, 600]},
            ],
        }
        detail_data = {
            "title": "XHR 标题",
            "author": "示例作者",
            "author_sec_uid": "MS4wLjAB_author",
            "publish_time": "2026-05-01 08:00:00",
            "paragraphs": ["短摘要"],
            "inline_images": [
                {"index": 1, "url": "https://cdn.example.com/1.jpg", "alt": "", "natural_size": [800, 600]},
                {"index": 2, "url": "https://cdn.example.com/2.jpg", "alt": "", "natural_size": [900, 500]},
            ],
        }
        merged = dread.merge_article_data(dom_data, detail_data, page_title="DOM 标题 - 抖音")
        self.assertEqual(merged["title"], "DOM 标题")
        self.assertEqual(merged["text_source"], "dom")
        self.assertEqual(len(merged["paragraphs"]), 2)
        self.assertEqual(len(merged["inline_images"]), 2)
        self.assertEqual(merged["inline_images"][0]["index"], 1)
        self.assertEqual(merged["inline_images"][1]["index"], 2)


class TestCommentsAndRepliesParsing(unittest.TestCase):
    def test_network_capture_distinguishes_comment_list_and_reply(self):
        net = dread.NetworkCapture()
        fake_cdp = mock.MagicMock()
        fake_cdp.events = [
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "r1",
                    "response": {
                        "status": 200,
                        "url": "https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=7000000000000000001",
                    },
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "r2",
                    "response": {
                        "status": 200,
                        "url": "https://www.douyin.com/aweme/v1/web/comment/list/?aweme_id=7000000000000000001&cursor=0&count=20",
                    },
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "r3",
                    "response": {
                        "status": 200,
                        "url": "https://www.douyin.com/aweme/v1/web/comment/list/reply/?item_id=7000000000000000001&comment_id=7000000000000001001&cursor=0&count=10",
                    },
                },
            },
            {"method": "Network.loadingFinished", "params": {"requestId": "r1"}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r2"}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r3"}},
        ]
        bodies = {
            "r1": {"body": json.dumps({"aweme_detail": {"aweme_id": "7000000000000000001", "aweme_type": 0}})},
            "r2": {"body": json.dumps({"status_code": 0, "total": 10, "comments": [{"cid": "7000000000000001001", "aweme_id": "7000000000000000001", "text": "主评论"}]})},
            "r3": {"body": json.dumps({"status_code": 0, "total": 1, "comments": [{"cid": "7000000000000001002", "aweme_id": "7000000000000000001", "text": "子回复"}]})},
        }
        fake_cdp.call.side_effect = lambda method, params, timeout=4.0: bodies[params["requestId"]]

        net.collect(fake_cdp)
        self.assertEqual(len(net.details), 1)
        self.assertEqual(len(net.comment_lists), 1)
        self.assertEqual(len(net.comment_replies), 1)
        self.assertEqual(net.comment_list_meta[0]["cursor"], "0")
        self.assertEqual(net.comment_reply_meta[0]["comment_id"], "7000000000000001001")
        self.assertEqual(net.find_detail("7000000000000000001")["aweme_type"], 0)

    def test_parse_comment_item_is_author_not_confused_with_author_digged(self):
        c_reader = dread.parse_comment_item(
            {
                "cid": "7000000000000001001",
                "text": "很有启发",
                "digg_count": 5,
                "reply_comment_total": 1,
                "create_time": 1700000100,
                "ip_label": "浙江",
                "is_author_digged": True,  # Author liked it, NOT written by author!
                "user": {"nickname": "测试用户A", "sec_uid": "MS4wLjAB_userA", "uid": "1001"},
            },
            work_author_sec_uid="MS4wLjAB_author",
            work_author_uid="9999",
        )
        self.assertFalse(c_reader["is_author"])
        self.assertEqual(c_reader["sec_uid"], "MS4wLjAB_userA")
        self.assertEqual(c_reader["ip_label"], "浙江")

        c_author = dread.parse_comment_item(
            {
                "cid": "7000000000000001002",
                "text": "感谢大家支持",
                "label_type": 1,
                "label_text": "作者",
                "user": {"nickname": "示例作者", "sec_uid": "MS4wLjAB_author", "uid": "9999"},
            },
            work_author_sec_uid="MS4wLjAB_author",
        )
        self.assertTrue(c_author["is_author"])

        c_sticker = dread.parse_comment_item({"cid": "7000000000000001003", "text": "", "sticker": {"id": 1}})
        self.assertEqual(c_sticker["text"], "[表情包]")

        c_img = dread.parse_comment_item({"cid": "7000000000000001004", "text": "", "image_list": [{"uri": "x"}]})
        self.assertEqual(c_img["text"], "[图片评论]")

    def test_merge_comments_pagination_and_sub_replies_and_replies_of(self):
        aid = "7000000000000000001"
        page1 = {
            "status_code": 0,
            "total": 4,
            "cursor": 2,
            "has_more": 1,
            "comments": [
                {
                    "cid": "7000000000000001001",
                    "aweme_id": aid,
                    "text": "第一条评论",
                    "digg_count": 30,
                    "reply_comment_total": 2,
                    "create_time": 1700000001,
                    "ip_label": "北京",
                    "user": {"nickname": "测试用户A", "sec_uid": "sec_a"},
                    "reply_comment": [
                        {
                            "cid": "7000000000000002001",
                            "reply_id": "7000000000000001001",
                            "text": "内联预览回复",
                            "user": {"nickname": "示例作者", "sec_uid": "sec_author"},
                            "label_type": 1,
                        }
                    ],
                },
                {
                    "cid": "7000000000000001002",
                    "aweme_id": aid,
                    "text": "第二条评论",
                    "digg_count": 10,
                    "reply_comment_total": 0,
                    "create_time": 1700000002,
                    "user": {"nickname": "测试用户B", "sec_uid": "sec_b"},
                },
            ],
        }
        page2 = {
            "status_code": 0,
            "total": 4,
            "cursor": 4,
            "has_more": 0,
            "comments": [
                {
                    "cid": "7000000000000001003",
                    "aweme_id": aid,
                    "text": "第三条评论",
                    "digg_count": 5,
                    "reply_comment_total": 1,
                    "create_time": 1700000003,
                    "user": {"nickname": "测试用户C", "sec_uid": "sec_c"},
                },
            ],
        }
        reply_pl1 = {
            "status_code": 0,
            "comments": [
                # Duplicate of inline reply (should dedupe!)
                {
                    "cid": "7000000000000002001",
                    "aweme_id": aid,
                    "reply_id": "7000000000000001001",
                    "text": "内联预览回复",
                    "user": {"nickname": "示例作者", "sec_uid": "sec_author"},
                    "label_type": 1,
                },
                {
                    "cid": "7000000000000002002",
                    "aweme_id": aid,
                    "root_comment_id": "7000000000000001001",
                    "reply_id": "7000000000000001001",
                    "reply_to_reply_id": "7000000000000002001",
                    "reply_to_username": "示例作者",
                    "level": 2,
                    "text": "楼中楼追评",
                    "digg_count": 2,
                    "create_time": 1700000090,
                    "ip_label": "广东",
                    "user": {"nickname": "测试用户A", "sec_uid": "sec_a"},
                },
            ],
        }
        # Sub-reply payload relying on request URL comment_id fallback (reply_id omitted)
        reply_pl3 = {
            "status_code": 0,
            "comments": [
                {
                    "cid": "7000000000000002003",
                    "aweme_id": aid,
                    "text": "第三条评论的子回复",
                    "user": {"nickname": "测试用户D", "sec_uid": "sec_d"},
                },
            ],
        }

        comments, meta = dread.merge_comments_and_replies(
            [page1, page2],
            [reply_pl1, reply_pl3],
            aweme_id=aid,
            limit=2,
            work_author_sec_uid="sec_author",
            comment_list_meta=[
                {"aweme_id": aid, "cursor": "0"},
                {"aweme_id": aid, "cursor": "2"},
            ],
            comment_reply_meta=[
                {"item_id": aid, "comment_id": "7000000000000001001"},
                {"item_id": aid, "comment_id": "7000000000000001003"},
            ],
            replies_of="7000000000000001003",
        )
        # Pagination preserved order: c1, c2, plus c3 included because replies_of requested it
        self.assertEqual([c["cid"] for c in comments], ["7000000000000001001", "7000000000000001002", "7000000000000001003"])
        # Sub-replies on c1 deduped properly (2 unique replies)
        self.assertEqual([r["cid"] for r in comments[0]["replies"]], ["7000000000000002001", "7000000000000002002"])
        self.assertTrue(comments[0]["replies"][0]["is_author"])
        self.assertEqual(comments[0]["replies"][1]["reply_to_username"], "示例作者")
        # Sub-reply on c3 mapped via comment_id URL param and returned in target_replies
        self.assertEqual(len(meta["target_replies"]), 1)
        self.assertEqual(meta["target_replies"][0]["cid"], "7000000000000002003")
        self.assertEqual(meta["xhr_total"], 4)
        self.assertFalse(meta["has_more"])

    def test_detect_comments_restricted_all_sources(self):
        # 1. Open work
        self.assertEqual(
            dread.detect_comments_restricted(
                {"status": {"allow_comment": True}, "comment_permission_info": {"can_comment": True, "comment_permission_status": 0}},
                [{"status_code": 0, "comments": []}],
                {"restricted_text": "", "panel_text": "暂无评论"},
            ),
            (False, ""),
        )
        # 2. status.allow_comment = False
        ok, reason = dread.detect_comments_restricted({"status": {"allow_comment": False}})
        self.assertTrue(ok)
        self.assertIn("allow_comment", reason)
        # 3. aweme_control.can_comment = False & can_show_comment = False (status.allow_comment omitted)
        ok, reason = dread.detect_comments_restricted({"aweme_control": {"can_comment": False}})
        self.assertTrue(ok)
        self.assertIn("can_comment", reason)
        ok, reason = dread.detect_comments_restricted({"aweme_control": {"can_comment": True, "can_show_comment": False}})
        self.assertTrue(ok)
        self.assertIn("can_show_comment", reason)
        # 4. comment_permission_info.comment_permission_status != 0 & can_comment = False
        ok, reason = dread.detect_comments_restricted({"comment_permission_info": {"can_comment": False, "comment_permission_status": 0}})
        self.assertTrue(ok)
        self.assertIn("comment_permission_info", reason)
        ok, reason = dread.detect_comments_restricted({"comment_permission_info": {"comment_permission_status": 1}})
        self.assertTrue(ok)
        self.assertIn("friends", reason)
        # 5. XHR status_code 3002123 (translated cleanly via douyin_cdp.translate_douyin_error)
        ok, reason = dread.detect_comments_restricted(None, [{"status_code": 3002123, "status_msg": ""}])
        self.assertTrue(ok)
        self.assertIn("3002123", reason)
        self.assertIn("作者限制评论", reason)
        # 6. DOM hint text
        ok, reason = dread.detect_comments_restricted(None, [], {"panel_text": "作者仅允许互关朋友评论"})
        self.assertTrue(ok)
        self.assertIn("dom:", reason)


class TestBudgetTimeoutAndHeartbeat(unittest.TestCase):
    def test_budget_deadline_and_cleanup_buffer(self):
        clk = FakeClock(100.0)
        b = dread.ReadBudget(timeout_s=25.0, heartbeat_s=5.0, clock=clk)
        self.assertAlmostEqual(b.remaining(), 23.0)
        self.assertFalse(b.expired())
        self.assertAlmostEqual(b.cap_timeout(10.0), 10.0)

        clk.advance(20.0)
        self.assertAlmostEqual(b.remaining(), 3.0)
        self.assertAlmostEqual(b.cap_timeout(10.0), 3.0)

        clk.advance(3.5)
        self.assertTrue(b.expired())
        self.assertTrue(b.timed_out)
        self.assertEqual(b.cap_timeout(10.0), 0.0)

        # Unlimited budget (timeout=0)
        b_inf = dread.ReadBudget(timeout_s=0.0, heartbeat_s=0.0, clock=clk)
        self.assertIsNone(b_inf.remaining())
        self.assertFalse(b_inf.expired())
        self.assertEqual(b_inf.cap_timeout(12.0), 12.0)

    def test_heartbeat_writes_stderr_only_and_stdout_stays_empty(self):
        clk = FakeClock(500.0)
        b = dread.ReadBudget(timeout_s=45.0, heartbeat_s=5.0, clock=clk)

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            # Too early (0s elapsed < 5s) -> silent
            self.assertFalse(b.maybe_heartbeat("detect", "kind=pending"))
            clk.advance(4.9)
            self.assertFalse(b.maybe_heartbeat("detect", "kind=pending"))
            # Hits 5.0s -> emits to stderr only!
            clk.advance(0.2)
            self.assertTrue(b.maybe_heartbeat("read_note", "slides=2/6"))
            # Immediate repeat suppressed
            self.assertFalse(b.maybe_heartbeat("read_note", "slides=3/6"))
            # Next 5s tick emits again
            clk.advance(5.0)
            self.assertTrue(b.maybe_heartbeat("read_note", "slides=5/6"))

        self.assertEqual(out_buf.getvalue(), "")
        err_lines = err_buf.getvalue().strip().splitlines()
        self.assertEqual(len(err_lines), 2)
        self.assertIn("[douyin-ctl]", err_lines[0])
        self.assertIn("read_note", err_lines[0])
        self.assertIn("slides=2/6", err_lines[0])
        self.assertEqual(b.heartbeat_count, 2)

        # Disabled heartbeat (heartbeat=0) emits nothing even after long time
        b_off = dread.ReadBudget(timeout_s=45.0, heartbeat_s=0.0, clock=clk)
        out_buf2 = io.StringIO()
        err_buf2 = io.StringIO()
        with redirect_stdout(out_buf2), redirect_stderr(err_buf2):
            clk.advance(30.0)
            self.assertFalse(b_off.maybe_heartbeat("read_video", "frames=1/3", force=True))
        self.assertEqual(out_buf2.getvalue(), "")
        self.assertEqual(err_buf2.getvalue(), "")


class TestSingleLoadAndGracefulTimeoutIntegration(unittest.TestCase):
    def test_run_read_auto_single_load_redirect_to_article_navigates_once(self):
        """Bare ID redirecting to /article/ must navigate ONCE, skip video/note waits, and parse article cleanly."""
        aid = "7000000000000000011"
        article_url = f"https://www.douyin.com/article/{aid}"
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasArticleDom" in expr:
                return {
                    "url": article_url,
                    "ready_state": "complete",
                    "has_video_el": False,
                    "has_video_ready": False,
                    "has_note_detail": False,
                    "has_carousel_counter": False,
                    "has_note_images": False,
                    "has_article_dom": True,
                    "article_text_len": 400,
                }
            if "inlineImages" in expr:
                return {
                    "url": article_url,
                    "page_title": "长文测试标题 - 抖音",
                    "title": "长文测试标题",
                    "author": "示例作者",
                    "publish_time": "发布时间：2026-06-01",
                    "paragraphs": ["这是长文第一段内容。", "这是长文第二段内容。"],
                    "raw_text": "这是长文第一段内容。\n这是长文第二段内容。",
                    "inline_images": [
                        {"index": 1, "url": "https://cdn.example.com/a1.jpg", "alt": "配图1", "natural_size": [1000, 600]}
                    ],
                    "has_container": True,
                }
            if "hasCaptchaText" in expr:
                return {
                    "url": article_url,
                    "title": "长文测试标题 - 抖音",
                    "hasCaptchaText": False,
                    "visibleCaptchaBoxes": 0,
                    "loginBlocking": False,
                    "unavailable": False,
                }
            if "autoplay_exists" in expr:
                return {"play_data_state": None, "has_pause_cls": None, "media": [], "autoplay_exists": False}
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 1, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": [{"author": "测试用户A", "text": "写得好", "is_author": False, "replies": []}]}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.side_effect = lambda m, p=None, timeout=15.0: (
            {"cookies": [{"name": "sessionid"}]} if m == "Network.getCookies" else {}
        )

        args = argparse.Namespace(
            target=aid,
            kind="auto",
            comments_only=False,
            out_dir=tempfile.gettempdir(),
            quality=82,
            clip="player",
            frames=0,
            max_frames=12,
            comments_limit=5,
            capture_images=False,
            fixed_names=False,
            clean_before=False,
            no_cleanup=True,
            keep_page=False,
            timeout=30.0,
            heartbeat=0.0,
        )

        with mock.patch.object(dread, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dread, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dread, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dread.cdpmod, "scroll_to_comment_section", return_value={"scrolled": True}):
            res, code = dread.run_read_auto(args)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["type"], "article")
        self.assertEqual(res["title"], "长文测试标题")
        self.assertEqual(res["author"], "示例作者")
        self.assertIn("这是长文第一段内容。", res["article_text"])
        self.assertEqual(len(res["inline_images"]), 1)
        self.assertEqual(len(res["hot_comments"]), 1)
        self.assertTrue(res["read_complete"])
        self.assertFalse(res["timed_out"])

        # Assert SINGLE Page.navigate (zero double load!) and single park!
        nav_calls = [c for c in fake_cdp.call.call_args_list if c.args and c.args[0] == "Page.navigate"]
        self.assertEqual(len(nav_calls), 1)
        self.assertEqual(mock_park.call_count, 1)

    def test_run_read_auto_comments_only_delegates_to_run_comments(self):
        args = argparse.Namespace(target="7000000000000000001", kind="auto", comments_only=True)
        with mock.patch.object(dread, "run_comments", return_value=({"ok": True, "comments": []}, 0)) as m_comm:
            res, code = dread.run_read_auto(args)
        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(m_comm.call_count, 1)

    def test_note_graceful_partial_return_on_timeout(self):
        """When timeout triggers mid-slide loop, returns collected slides + timed_out=True + timeout_exceeded."""
        aid = "7000000000000000012"
        note_url = f"https://www.douyin.com/note/{aid}"
        clk = FakeClock(1000.0)
        budget = dread.ReadBudget(timeout_s=10.0, heartbeat_s=2.0, clock=clk)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()

        with tempfile.TemporaryDirectory() as tmpdir:
            def fake_capture(path, quality=82, clip=None):
                # Advance clock past deadline after capturing slide 1
                clk.advance(9.0)
                return {"screenshot_path": str(path), "bytes": 8192, "sha256": "abc123def4567890"}

            fake_cdp.capture_jpeg.side_effect = fake_capture
            fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

            def fake_eval(expr, await_promise=False, timeout=15.0):
                if "hasImg" in expr and "hasCtrl" in expr:
                    return {"url": note_url, "hasImg": True, "hasCtrl": True}
                if "hasCaptchaText" in expr:
                    return {"url": note_url, "title": "图文测试 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "loginBlocking": False, "unavailable": False}
                if "autoplay_exists" in expr:
                    return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
                if "found_visible_list" in expr:
                    return {"found_visible_list": False, "total_dom_items": 0, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
                if expr == "location.href":
                    return note_url
                return {}

            fake_cdp.eval_js.side_effect = fake_eval

            slide1_state = {
                "has_pc": True,
                "url": note_url,
                "pc_rect": {"x": 0, "y": 0, "width": 600, "height": 800},
                "counter": {"cur": 1, "total": 4, "text": "1/4"},
                "active_img": {"src": "https://cdn.example.com/s1.jpg", "complete": True, "natW": 800, "natH": 1000, "rect": [0, 0, 600, 800]},
                "unique_img_count": 4,
            }
            args = argparse.Namespace(
                target=aid,
                out_dir=tmpdir,
                quality=82,
                clip="player",
                comments_limit=5,
                fixed_names=False,
                clean_before=False,
                no_cleanup=True,
                keep_page=False,
            )

            err_buf = io.StringIO()
            with redirect_stderr(err_buf), \
                 mock.patch.object(dread, "_get_note_carousel_state", return_value=slide1_state), \
                 mock.patch.object(dread, "_wait_slide_settled", return_value=slide1_state), \
                 mock.patch.object(dread, "_extract_note_meta", return_value={"title": "图文标题", "author": "示例作者", "publish_time": ""}), \
                 mock.patch.object(dread.time, "sleep", return_value=None):
                res, code = dread._read_note_on_page(fake_cdp, net, args, note_url, aid, budget, t0=1000.0)

        self.assertEqual(code, 4)
        self.assertFalse(res["ok"])
        self.assertFalse(res["read_complete"])
        self.assertTrue(res["timed_out"])
        self.assertIn("timeout_exceeded", res["missing"])
        # Partial slide 1 was preserved!
        self.assertEqual(len(res["images"]), 1)
        self.assertEqual(res["images"][0]["index"], 1)
        # Heartbeat emitted to stderr when slide 1 captured after 9s > 2s interval
        self.assertIn("[douyin-ctl]", err_buf.getvalue())

    def test_run_comments_fast_path_with_replies_and_restriction(self):
        aid = "7000000000000000013"
        video_url = f"https://www.douyin.com/video/{aid}"
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []

        # Pre-seed captured XHR payloads via NetworkCapture side effect
        def fake_collect(self_net, cdp):
            if not self_net.details:
                self_net.details.append({
                    "aweme_detail": {
                        "aweme_id": aid,
                        "aweme_type": 0,
                        "desc": "视频标题测试",
                        "author": {"nickname": "示例作者", "sec_uid": "sec_author"},
                        "statistics": {"comment_count": 2},
                        "status": {"allow_comment": True},
                    }
                })
            if not self_net.comment_lists:
                self_net.comment_lists.append({
                    "status_code": 0,
                    "total": 2,
                    "cursor": 2,
                    "has_more": 0,
                    "comments": [
                        {
                            "cid": "7000000000000003001",
                            "aweme_id": aid,
                            "text": "主评论1",
                            "digg_count": 8,
                            "reply_comment_total": 1,
                            "create_time": 1700000500,
                            "ip_label": "上海",
                            "user": {"nickname": "测试用户A", "sec_uid": "sec_a"},
                        },
                        {
                            "cid": "7000000000000003002",
                            "aweme_id": aid,
                            "text": "主评论2",
                            "digg_count": 3,
                            "reply_comment_total": 0,
                            "create_time": 1700000510,
                            "ip_label": "北京",
                            "user": {"nickname": "示例作者", "sec_uid": "sec_author"},
                        },
                    ],
                })
                self_net.comment_list_meta.append({"aweme_id": aid, "cursor": "0"})

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasArticleDom" in expr:
                return {"url": video_url, "has_video_ready": True, "has_article_dom": False, "has_note_detail": False}
            if "hasCaptchaText" in expr:
                return {"url": video_url, "title": "视频标题测试 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if "findExpandBtn" in expr:
                return {"found": True, "label": "展开1条回复", "x": 220.0, "y": 420.0}
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 2, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.side_effect = lambda m, p=None, timeout=15.0: (
            {"cookies": [{"name": "sessionid"}]} if m == "Network.getCookies" else {}
        )

        # Inject reply payload when expand is called
        orig_collect = fake_collect
        call_count = {"n": 0}
        def fake_collect_with_replies(self_net, cdp):
            orig_collect(self_net, cdp)
            call_count["n"] += 1
            if call_count["n"] >= 3 and not self_net.comment_replies:
                self_net.comment_replies.append({
                    "status_code": 0,
                    "comments": [
                        {
                            "cid": "7000000000000004001",
                            "aweme_id": aid,
                            "reply_id": "7000000000000003001",
                            "text": "谢谢评论",
                            "digg_count": 1,
                            "create_time": 1700000600,
                            "ip_label": "上海",
                            "user": {"nickname": "示例作者", "sec_uid": "sec_author"},
                        }
                    ],
                })
                self_net.comment_reply_meta.append({"item_id": aid, "comment_id": "7000000000000003001"})

        args = argparse.Namespace(
            target=aid,
            limit=20,
            with_replies=True,
            max_reply_threads=5,
            replies_of="",
            sort="hot",
            keep_page=False,
            timeout=25.0,
            heartbeat=0.0,
        )

        with mock.patch.object(dread, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dread, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dread.NetworkCapture, "collect", fake_collect_with_replies), \
             mock.patch.object(dread, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dread.cdpmod, "scroll_to_comment_section", return_value={"scrolled": True}):
            res, code = dread.run_comments(args)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["aweme_id"], aid)
        self.assertEqual(res["title"], "视频标题测试")
        self.assertEqual(res["author"], "示例作者")
        self.assertEqual(res["comment_count"], 2)
        self.assertFalse(res["comments_restricted"])
        self.assertFalse(res["timed_out"])
        self.assertEqual(len(res["comments"]), 2)
        self.assertEqual(len(res["comments"][0]["replies"]), 1)
        self.assertTrue(res["comments"][0]["replies"][0]["is_author"])
        self.assertTrue(res["comments"][1]["is_author"])
        # Zero JPEG screenshots taken, and inner <span> click_point dispatched on expand button!
        self.assertEqual(fake_cdp.capture_jpeg.call_count, 0)
        fake_cdp.click_point.assert_called_once_with(220.0, 420.0)
        self.assertEqual(mock_park.call_count, 1)

    def test_run_read_auto_single_load_redirect_to_note_navigates_once(self):
        """Bare ID redirecting to /note/ must navigate ONCE and dispatch straight to _read_note_on_page."""
        aid = "7000000000000000014"
        note_url = f"https://www.douyin.com/note/{aid}"
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasArticleDom" in expr:
                return {
                    "url": note_url,
                    "ready_state": "complete",
                    "has_video_el": False,
                    "has_video_ready": False,
                    "has_note_detail": True,
                    "has_carousel_counter": True,
                    "has_note_images": True,
                    "has_article_dom": False,
                    "article_text_len": 0,
                }
            return {}

        fake_cdp.eval_js.side_effect = fake_eval

        args = argparse.Namespace(
            target=aid,
            kind="auto",
            comments_only=False,
            keep_page=False,
            timeout=30.0,
            heartbeat=0.0,
        )

        with mock.patch.object(dread, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dread, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dread, "_read_note_on_page", return_value=({"ok": True, "type": "note", "aweme_id": aid, "read_complete": True}, 0)) as mock_note, \
             mock.patch.object(dread, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park:
            res, code = dread.run_read_auto(args)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["type"], "note")
        self.assertEqual(mock_note.call_count, 1)
        nav_calls = [c for c in fake_cdp.call.call_args_list if c.args and c.args[0] == "Page.navigate"]
        self.assertEqual(len(nav_calls), 1)
        self.assertEqual(mock_park.call_count, 1)

    def test_video_graceful_partial_return_on_timeout(self):
        """Video frame extraction stops gracefully on timeout and returns already-extracted frames."""
        aid = "7000000000000000015"
        video_url = f"https://www.douyin.com/video/{aid}"
        clk = FakeClock(2000.0)
        budget = dread.ReadBudget(timeout_s=10.0, heartbeat_s=0.0, clock=clk)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()

        with tempfile.TemporaryDirectory() as tmpdir:
            def fake_eval(expr, await_promise=False, timeout=15.0):
                if "vOk" in expr:
                    return {"url": video_url, "vOk": True}
                if "hasCaptchaText" in expr:
                    return {"url": video_url, "title": "视频超时测试 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "loginBlocking": False, "unavailable": False}
                if "autoplay_exists" in expr:
                    return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
                if "current_src" in expr:
                    return {"ua": "Mozilla/5.0", "page_title": "视频超时测试 - 抖音", "desc": "视频文案", "author": "示例作者", "duration": 90.0, "vw": 1080, "vh": 1920, "current_src": "", "sources": []}
                if "found_visible_list" in expr:
                    return {"found_visible_list": False, "total_dom_items": 0, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
                if expr == "location.href":
                    return video_url
                return True

            fake_cdp.eval_js.side_effect = fake_eval
            fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

            seek_calls = {"n": 0}
            def fake_seek(cdp, ts, prev_grid=None, timeout=14.0):
                seek_calls["n"] += 1
                if seek_calls["n"] == 1:
                    clk.advance(9.0)  # Exceed deadline after frame 1
                return {
                    "ok": True,
                    "actual_t": ts,
                    "luma_mean": 80.0,
                    "non_zero_pct": 95.0,
                    "stale_frame": False,
                    "grid": [80] * 576,
                    "rect": {"x": 0, "y": 0, "width": 600, "height": 800},
                }

            fake_cdp.capture_jpeg.return_value = {"screenshot_path": str(Path(tmpdir) / "f1.jpg"), "bytes": 4096, "sha256": "1111222233334444"}
            args = argparse.Namespace(
                target=aid,
                out_dir=tmpdir,
                quality=82,
                clip="player",
                frames=0,
                max_frames=12,
                comments_limit=5,
                fixed_names=False,
                clean_before=False,
                no_cleanup=True,
                keep_page=False,
            )

            with mock.patch.object(dread, "_browser_seek_and_check", side_effect=fake_seek), \
                 mock.patch.object(dread.cdpmod, "reset_page_scroll_top", return_value=None), \
                 mock.patch.object(dread.time, "sleep", return_value=None):
                res, code = dread._read_video_on_page(fake_cdp, net, args, video_url, aid, budget, t0=2000.0)

        self.assertEqual(code, 4)
        self.assertFalse(res["ok"])
        self.assertTrue(res["timed_out"])
        self.assertIn("timeout_exceeded", res["missing"])
        self.assertEqual(len(res["frames"]), 1)
        self.assertEqual(seek_calls["n"], 1)

    def test_comments_graceful_partial_return_on_timeout(self):
        """Comments scroll loop stops gracefully on timeout and returns already-collected comments."""
        aid = "7000000000000000016"
        video_url = f"https://www.douyin.com/video/{aid}"
        clk = FakeClock(3000.0)
        budget = dread.ReadBudget(timeout_s=10.0, heartbeat_s=0.0, clock=clk)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()
        net.details.append({
            "aweme_detail": {
                "aweme_id": aid,
                "aweme_type": 0,
                "desc": "评论超时测试",
                "author": {"nickname": "示例作者", "sec_uid": "sec_author"},
                "statistics": {"comment_count": 50},
            }
        })
        net.comment_lists.append({
            "status_code": 0,
            "total": 50,
            "cursor": 1,
            "has_more": 1,
            "comments": [
                {"cid": "7000000000000005001", "aweme_id": aid, "text": "已采集的首条评论", "user": {"nickname": "测试用户A", "sec_uid": "sec_a"}}
            ],
        })
        net.comment_list_meta.append({"aweme_id": aid, "cursor": "0"})

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasArticleDom" in expr:
                return {"url": video_url, "has_video_ready": True}
            if "hasCaptchaText" in expr:
                return {"url": video_url, "title": "评论超时测试 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 1, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        def fake_scroll(*_a, **_kw):
            clk.advance(9.0)
            return {"moved": True, "reached_edge": False}

        args = argparse.Namespace(
            target=aid,
            limit=30,
            with_replies=False,
            max_reply_threads=5,
            replies_of="",
            sort="hot",
            keep_page=False,
        )

        with mock.patch.object(dread.cdpmod, "scroll_to_comment_section", return_value={"scrolled": True}), \
             mock.patch.object(dread.cdpmod, "human_scroll", side_effect=fake_scroll):
            res, code = dread._read_comments_on_page(fake_cdp, net, args, video_url, aid, budget, t0=3000.0)

        self.assertEqual(code, 4)
        self.assertFalse(res["ok"])
        self.assertTrue(res["timed_out"])
        self.assertIn("timeout_exceeded", res["missing"])
        self.assertEqual(len(res["comments"]), 1)
        self.assertEqual(res["comments"][0]["cid"], "7000000000000005001")

    def test_video_direct_early_exits_on_article_redirect(self):
        """Calling _read_video_on_page directly still exits immediately on /article/ redirect instead of burning 12s."""
        aid = "7000000000000000017"
        article_url = f"https://www.douyin.com/article/{aid}"
        budget = dread.ReadBudget(timeout_s=30.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "vOk" in expr:
                return {"url": article_url, "vOk": False}
            if "hasCaptchaText" in expr:
                return {"url": article_url, "title": "长文 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "loginBlocking": False, "unavailable": False}
            return {}

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        args = argparse.Namespace(target=aid, keep_page=False)
        with mock.patch.object(dread.time, "sleep", return_value=None):
            res, code = dread._read_video_on_page(fake_cdp, net, args, f"https://www.douyin.com/video/{aid}", aid, budget, t0=1000.0)

        self.assertEqual(code, 4)
        self.assertFalse(res["ok"])
        self.assertIn("redirected_to_article", res["missing"])
        # Only 1 hydration probe iteration before immediate break!
        probe_calls = [c for c in fake_cdp.eval_js.call_args_list if "vOk" in c.args[0]]
        self.assertEqual(len(probe_calls), 1)

    def test_cmd_subcommands_fast_fail_on_chat_url_pure_json_stdout(self):
        for fn, ns in (
            (dread.cmd_read_subcommand, argparse.Namespace(target="https://www.douyin.com/chat", kind="auto", no_lock=True)),
            (dread.cmd_comments_subcommand, argparse.Namespace(target="https://www.douyin.com/chat", no_lock=True)),
        ):
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                with self.assertRaises(SystemExit) as ctx:
                    fn(ns)
            self.assertEqual(ctx.exception.code, 2)
            payload = json.loads(out_buf.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "refused_chat_url_on_work_tab")
            self.assertEqual(err_buf.getvalue(), "")

    def test_network_enable_passes_buffer_caps_across_entry_points(self):
        aid = "7000000000000000018"
        for runner, inner_name, extra in (
            (dread.run_read_auto, "_read_video_on_page", {"kind": "auto", "comments_only": False}),
            (dread.run_read_note, "_read_note_on_page", {}),
            (dread.run_read_video, "_read_video_on_page", {}),
            (dread.run_read_article, "_read_article_on_page", {}),
            (dread.run_comments, "_read_comments_on_page", {}),
        ):
            fake_cdp = mock.MagicMock()
            fake_cdp.events = []
            args = argparse.Namespace(target=aid, keep_page=True, timeout=20.0, heartbeat=0.0, **extra)
            with mock.patch.object(dread, "get_work_tab", return_value={"id": "t1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dread, "CDPClient", return_value=fake_cdp), \
                 mock.patch.object(dread, "_detect_work_on_page", return_value={"detected_type": "video", "detail_obj": None, "url": f"https://www.douyin.com/video/{aid}", "aweme_id": aid, "early_safety": None}), \
                 mock.patch.object(dread, inner_name, return_value=({"ok": True}, 0)):
                res, code = runner(args)
            self.assertEqual(code, 0)
            self.assertTrue(res["ok"])
            net_calls = [c for c in fake_cdp.call.call_args_list if c.args and c.args[0] == "Network.enable"]
            self.assertEqual(len(net_calls), 1, f"expected 1 Network.enable in {runner.__name__}")
            self.assertEqual(net_calls[0].args[1], cdpmod.NETWORK_ENABLE_PARAMS)

    def test_read_article_skips_heavy_dom_scan_when_xhr_article_complete(self):
        aid = "7000000000000000019"
        article_url = f"https://www.douyin.com/article/{aid}"
        budget = dread.ReadBudget(timeout_s=30.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()

        detail_obj = {
            "aweme_id": aid,
            "aweme_type": 163,
            "create_time": 1700000000,
            "author": {"nickname": "示例作者", "sec_uid": "MS4wLjAB_author"},
            "article_info": {
                "article_title": "完整 XHR 长文标题",
                "read_time": "2分钟",
                "article_content": json.dumps({
                    "long_article_abstract": "完整摘要",
                    "markdown": "第一段完整正文内容。\n\n第二段完整正文内容。",
                }, ensure_ascii=False),
                "fe_data": json.dumps({
                    "image_list": ["https://p3-sign.douyinpic.com/xhr_only.jpeg"],
                }, ensure_ascii=False),
            },
        }

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasCaptchaText" in expr:
                return {"url": article_url, "title": "完整 XHR 长文标题 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": None, "has_pause_cls": None, "media": [], "autoplay_exists": False}
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 0, "empty_hint": True, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}
        args = argparse.Namespace(target=aid, out_dir=tempfile.gettempdir(), keep_page=False, comments_limit=5, capture_images=False)

        with mock.patch.object(dread, "_extract_article_dom") as mock_dom, \
             mock.patch.object(dread.cdpmod, "scroll_to_comment_section", return_value={"scrolled": True}):
            res, code = dread._read_article_on_page(fake_cdp, net, args, article_url, aid, budget, t0=1000.0, detail_obj=detail_obj)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["read_complete"])
        self.assertEqual(mock_dom.call_count, 0)
        self.assertTrue(res["meta"]["dom_fallback_skipped"])
        self.assertEqual(res["meta"]["text_source"], "xhr")
        self.assertEqual(res["title"], "完整 XHR 长文标题")
        self.assertEqual(res["author"], "示例作者")
        self.assertIn("第一段完整正文内容。", res["article_text"])
        self.assertEqual(len(res["inline_images"]), 1)

    def test_read_article_uses_dom_fallback_when_xhr_missing_fields(self):
        aid = "7000000000000000020"
        article_url = f"https://www.douyin.com/article/{aid}"
        budget = dread.ReadBudget(timeout_s=30.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()

        # Incomplete XHR: missing author & article_content
        incomplete_detail = {"aweme_id": aid, "aweme_type": 163, "article_info": {"article_title": "仅有标题"}}
        dom_fallback = {
            "url": article_url,
            "page_title": "仅有标题 - 抖音",
            "title": "仅有标题",
            "author": "DOM 作者",
            "publish_time": "发布时间：2026-06-02",
            "paragraphs": ["来自 DOM 的补充正文。"],
            "raw_text": "来自 DOM 的补充正文。",
            "inline_images": [],
            "has_container": True,
        }

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasCaptchaText" in expr:
                return {"url": article_url, "title": "仅有标题 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": None, "has_pause_cls": None, "media": [], "autoplay_exists": False}
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 0, "empty_hint": True, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}
        args = argparse.Namespace(target=aid, out_dir=tempfile.gettempdir(), keep_page=False, comments_limit=5, capture_images=False)

        with mock.patch.object(dread, "_extract_article_dom", return_value=dom_fallback) as mock_dom, \
             mock.patch.object(dread.cdpmod, "scroll_to_comment_section", return_value={"scrolled": True}):
            res, code = dread._read_article_on_page(fake_cdp, net, args, article_url, aid, budget, t0=1000.0, detail_obj=incomplete_detail)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(mock_dom.call_count, 1)
        self.assertFalse(res["meta"]["dom_fallback_skipped"])
        self.assertEqual(res["author"], "DOM 作者")
        self.assertIn("来自 DOM 的补充正文。", res["article_text"])


class TestQAMatrixBugFixes(unittest.TestCase):
    """Targeted regression tests for Bugs 2, 6, and 9 from the 50-case QA matrix."""

    def test_parse_cn_count_text(self):
        self.assertEqual(dread.parse_cn_count_text("评论(2)"), 2)
        self.assertEqual(dread.parse_cn_count_text("评论(60022)"), 60022)
        self.assertEqual(dread.parse_cn_count_text("评论(1.2万)"), 12000)
        self.assertEqual(dread.parse_cn_count_text("3.5w"), 35000)
        self.assertIsNone(dread.parse_cn_count_text("评论"))

    def test_bug2_comments_never_false_ok_when_empty_with_comment_count_or_tab_not_found(self):
        aid = "7000000000000000021"
        note_url = f"https://www.douyin.com/note/{aid}"
        budget = dread.ReadBudget(timeout_s=20.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()
        net.details.append({
            "aweme_detail": {
                "aweme_id": aid,
                "aweme_type": 68,
                "desc": "图文测试作品",
                "author": {"nickname": "示例作者", "sec_uid": "sec_author"},
                "statistics": {"comment_count": 2},
                "status": {"allow_comment": True},
            }
        })

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasArticleDom" in expr:
                return {"url": note_url, "ready_state": "complete", "has_note_detail": True}
            if "hasCaptchaText" in expr:
                return {"url": note_url, "title": "图文测试 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "visibleLoginModal": False, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if expr == "location.href":
                return note_url
            if "found_visible_list" in expr:
                return {"found_visible_list": False, "total_dom_items": 0, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return False

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        args = argparse.Namespace(target=aid, limit=20, with_replies=False, max_reply_threads=5, replies_of="", sort="hot", keep_page=False)
        with mock.patch.object(dread, "_open_note_comments_tab", return_value={"clicked": False, "reason": "tab_not_found"}), \
             mock.patch.object(dread.time, "sleep", return_value=None):
            res, code = dread._read_comments_on_page(fake_cdp, net, args, note_url, aid, budget, t0=1000.0)

        self.assertEqual(code, 4)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "comment_tab_not_found")
        self.assertIn("comment_tab_not_found", res["missing"])
        self.assertEqual(res["comment_count"], 2)
        self.assertEqual(res["returned_top_level"], 0)

    def test_bug2_open_note_comments_tab_retries_transient_nav_and_parses_count(self):
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()
        budget = dread.ReadBudget(timeout_s=15.0, heartbeat_s=0.0)

        calls = {"n": 0}
        def fake_eval(expr, await_promise=False, timeout=15.0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("CDP error Runtime.evaluate: Inspected target navigated or closed")
            if "tabRe" in expr:
                return {"clicked": True, "label": "评论(60022)", "x": 1046.0, "y": 258.5}
            return 10

        fake_cdp.eval_js.side_effect = fake_eval
        with mock.patch.object(dread.time, "sleep", return_value=None):
            info = dread._open_note_comments_tab(fake_cdp, net, budget=budget)

        self.assertTrue(info["clicked"])
        self.assertEqual(info["ui_comment_count"], 60022)
        self.assertEqual(info["visible_comment_count"], 10)

    def test_bug2_scroll_visible_comment_list_targets_right_sidebar_not_hidden_copy0(self):
        fake_cdp = mock.MagicMock()
        # Probe returns Copy 1 right-sidebar visible scrollable comment-list coordinates
        fake_cdp.eval_js.side_effect = [
            {"found": True, "is_self_list": True, "px": 1077.0, "py": 466.0, "top": 0, "max_top": 900, "container": "comment-mainContent"},
            {"found": True, "is_self_list": True, "px": 1077.0, "py": 466.0, "top": 620, "max_top": 1400, "container": "comment-mainContent"},
        ]
        with mock.patch.object(dread.cdpmod, "human_scroll", return_value={"ok": True, "moved": True}) as mock_scroll:
            sres = dread._scroll_visible_comment_list(fake_cdp, delta_y=620)

        mock_scroll.assert_called_once_with(fake_cdp, 620, x=1077.0, y=466.0)
        self.assertTrue(sres["moved"])
        self.assertEqual(sres["scroll_delta"], 620)
        self.assertFalse(sres["reached_edge"])

    def test_bug2_sort_time_never_queries_document_and_preserves_comment_count(self):
        fake_cdp = mock.MagicMock()
        captured_exprs = []
        def fake_eval(expr, await_promise=False, timeout=15.0):
            captured_exprs.append(expr)
            return {"applied": False, "reason": "sort_control_not_found"}
        fake_cdp.eval_js.side_effect = fake_eval

        info = dread._try_switch_comment_sort(fake_cdp, "time")
        self.assertEqual(info["requested"], "time")
        self.assertFalse(info["applied"])
        self.assertEqual(info["reason"], "sort_not_supported_on_web")
        self.assertIn("不提供按时间排序", info["note"])
        # Strictly scoped — must NOT fall back to the bare `document` root!
        self.assertNotIn("|| document;", captured_exprs[0])
        self.assertIn("comment_panel_not_found", captured_exprs[0])

    def test_bug2_reconciles_late_note_redirect_and_subcommands_never_dump_traceback(self):
        aid = "7000000000000000022"
        video_url = f"https://www.douyin.com/video/{aid}"
        note_url = f"https://www.douyin.com/note/{aid}"
        budget = dread.ReadBudget(timeout_s=20.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()
        net.comment_lists.append({
            "status_code": 0,
            "total": 1,
            "cursor": 1,
            "has_more": 0,
            "comments": [{"cid": "7000000000000006001", "aweme_id": aid, "text": "重定向后的评论", "user": {"nickname": "测试用户A"}}],
        })
        net.comment_list_meta.append({"aweme_id": aid, "cursor": "0"})

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasCaptchaText" in expr:
                return {"url": video_url, "title": "测试 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "visibleLoginModal": False, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if expr == "location.href":
                # Late SPA redirect landed on /note/<id>!
                return note_url
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 1, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        args = argparse.Namespace(target=aid, limit=10, with_replies=False, max_reply_threads=5, replies_of="", sort="hot", keep_page=False)
        with mock.patch.object(dread, "_detect_work_on_page", return_value={"detected_type": "video", "reason": "fallback_video", "url": video_url, "aweme_id": aid, "detail_obj": None, "early_safety": None}), \
             mock.patch.object(dread, "_open_note_comments_tab", return_value={"clicked": True, "label": "评论(1)", "ui_comment_count": 1}) as mock_open_tab:
            res, code = dread._read_comments_on_page(fake_cdp, net, args, video_url, aid, budget, t0=1000.0)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["type"], "note")
        self.assertEqual(mock_open_tab.call_count, 1)

        # Unhandled CDP runtime error in cmd_comments_subcommand & cmd_read_subcommand -> pure JSON, exit 1
        for fn, patch_target, ns in (
            (dread.cmd_comments_subcommand, "run_comments", argparse.Namespace(target=aid, no_lock=True)),
            (dread.cmd_read_subcommand, "run_read_auto", argparse.Namespace(target=aid, kind="auto", no_lock=True)),
        ):
            out_buf = io.StringIO()
            with redirect_stdout(out_buf), \
                 mock.patch.object(dread, patch_target, side_effect=RuntimeError("Inspected target navigated or closed")):
                with self.assertRaises(SystemExit) as ctx:
                    fn(ns)
            self.assertEqual(ctx.exception.code, 1)
            payload = json.loads(out_buf.getvalue())
            self.assertFalse(payload["ok"])
            self.assertIn("Inspected target navigated or closed", payload["error"])
            self.assertEqual(payload["missing"], ["runtime_error"])

    def test_bug9_has_more_xhr_total_and_reply_threads_attached_consistency(self):
        aid = "7000000000000000023"
        # Duplicate page-0: stale preview has has_more=0, aligned primary has has_more=1 & inline reply
        stale_p0 = {
            "status_code": 0, "total": 45, "cursor": 7, "has_more": 0,
            "comments": [{"cid": "7000000000000007001", "aweme_id": aid, "text": "旧预览", "user": {"nickname": "用户X"}}],
        }
        primary_p0 = {
            "status_code": 0, "total": 45, "cursor": 7, "has_more": 1,
            "comments": [
                {
                    "cid": "7000000000000007001", "aweme_id": aid, "text": "热门主评1",
                    "reply_comment_total": 2,
                    "user": {"nickname": "测试用户A"},
                    "reply_comment": [{"cid": "7000000000000007101", "reply_id": "7000000000000007001", "text": "内联回复", "user": {"nickname": "示例作者"}}],
                },
                {
                    "cid": "7000000000000007002", "aweme_id": aid, "text": "热门主评2",
                    "reply_comment_total": 0,
                    "user": {"nickname": "测试用户B"},
                },
            ],
        }
        comments, meta = dread.merge_comments_and_replies(
            [stale_p0, primary_p0],
            [],
            aweme_id=aid,
            limit=20,
            dom_first_text="测试用户A 热门主评1",
            comment_list_meta=[{"aweme_id": aid, "cursor": "0"}, {"aweme_id": aid, "cursor": "0"}],
        )
        # Primary aligned payload's has_more=True must NOT be overwritten by stale_p0's has_more=0!
        self.assertTrue(meta["has_more"])
        self.assertTrue(meta["xhr_has_more"])
        self.assertEqual(meta["xhr_total"], 45)
        self.assertEqual(meta["returned_top_level"], 2)
        # Inline reply thread accurately counted in reply_threads_attached!
        self.assertEqual(meta["reply_threads_attached"], 1)
        self.assertEqual(meta["replies_attached"], 1)
        self.assertEqual(len(comments), 2)

    def test_bug6_check_safety_delegates_to_cdpmod_with_transient_nav_retry(self):
        fake_cdp = mock.MagicMock()
        good_res = {
            "has_login_cookie": True,
            "captcha_detected": False,
            "login_expired": False,
            "visible_login_modal": False,
            "unavailable": False,
            "url": "https://www.douyin.com/note/7000000000000000024",
            "title": "测试",
        }
        with mock.patch.object(
            dread.cdpmod,
            "check_safety",
            side_effect=[RuntimeError("Execution context was destroyed"), good_res],
        ) as mock_cs, mock.patch.object(dread.time, "sleep", return_value=None):
            res = dread.check_safety(fake_cdp)

        self.assertEqual(mock_cs.call_count, 2)
        self.assertFalse(res["login_expired"])
        self.assertTrue(res["has_login_cookie"])

    def test_bug2a_note_tab_cold_load_retry_and_fast_cdp_click_fallback(self):
        # 1. Verify _open_note_comments_tab waits up to 9s (capped by budget) and fires cdp.click_point fallback at >=0.4s
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()
        budget = dread.ReadBudget(timeout_s=25.0, heartbeat_s=0.0)

        t_state = {"now": 100.0}
        def fake_time():
            return t_state["now"]

        vis_checks = {"n": 0}
        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "tabRe" in expr:
                return {"clicked": True, "label": "评论(2)", "x": 1046.0, "y": 258.5}
            vis_checks["n"] += 1
            if vis_checks["n"] == 1:
                t_state["now"] += 0.45  # Exceeds 0.4s threshold -> should trigger cdp_click_fallback!
                return -1
            return 2

        fake_cdp.eval_js.side_effect = fake_eval
        with mock.patch.object(dread.time, "time", side_effect=fake_time), \
             mock.patch.object(dread.time, "sleep", return_value=None):
            info = dread._open_note_comments_tab(fake_cdp, net, budget=budget)

        self.assertTrue(info["clicked"])
        self.assertTrue(info.get("cdp_click_fallback"))
        fake_cdp.click_point.assert_called_once_with(1046.0, 258.5)
        self.assertEqual(info["visible_comment_count"], 2)

        # 2. Verify _read_comments_on_page retries _open_note_comments_tab once after initial tab_not_found
        aid = "7000000000000000025"
        note_url = f"https://www.douyin.com/note/{aid}"
        budget2 = dread.ReadBudget(timeout_s=20.0, heartbeat_s=0.0)
        fake_cdp2 = mock.MagicMock()
        fake_cdp2.events = []
        net2 = dread.NetworkCapture()
        net2.comment_lists.append({
            "status_code": 0, "total": 2, "cursor": 2, "has_more": 0,
            "comments": [
                {"cid": "7000000000000008001", "aweme_id": aid, "text": "冷启动评论1", "user": {"nickname": "测试用户A"}},
            ],
        })
        net2.comment_list_meta.append({"aweme_id": aid, "cursor": "0"})

        def fake_eval2(expr, await_promise=False, timeout=15.0):
            if "hasArticleDom" in expr:
                return {"url": note_url, "ready_state": "complete", "has_note_detail": True}
            if "hasCaptchaText" in expr:
                return {"url": note_url, "title": "冷启动测试 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "visibleLoginModal": False, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if expr == "location.href":
                return note_url
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 1, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp2.eval_js.side_effect = fake_eval2
        fake_cdp2.call.return_value = {"cookies": [{"name": "sessionid"}]}

        args = argparse.Namespace(target=aid, limit=10, with_replies=False, max_reply_threads=5, replies_of="", sort="hot", keep_page=False)
        with mock.patch.object(
            dread,
            "_open_note_comments_tab",
            side_effect=[{"clicked": False, "reason": "tab_not_found"}, {"clicked": True, "label": "评论(2)", "ui_comment_count": 2}],
        ) as mock_open, mock.patch.object(dread.time, "sleep", return_value=None):
            res2, code2 = dread._read_comments_on_page(fake_cdp2, net2, args, note_url, aid, budget2, t0=1000.0)

        self.assertEqual(code2, 0)
        self.assertTrue(res2["ok"])
        self.assertEqual(mock_open.call_count, 2)
        self.assertTrue(res2["meta"]["comments_tab"].get("retried"))

    def test_bug2e_with_replies_resets_comment_scroll_top_after_pagination(self):
        aid = "7000000000000000026"
        note_url = f"https://www.douyin.com/note/{aid}"
        budget = dread.ReadBudget(timeout_s=25.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()
        # Initial page has 1 comment (< limit=2) and has_more=1, so 1 scroll round runs!
        net.comment_lists.append({
            "status_code": 0, "total": 20, "cursor": 1, "has_more": 1,
            "comments": [
                {"cid": "7000000000000009001", "aweme_id": aid, "text": "热门1", "reply_comment_total": 3, "user": {"nickname": "测试用户A"}},
            ],
        })
        net.comment_list_meta.append({"aweme_id": aid, "cursor": "0"})

        call_order = []

        def fake_scroll(cdp, delta_y=620):
            call_order.append("scroll_down")
            net.comment_lists.append({
                "status_code": 0, "total": 20, "cursor": 2, "has_more": 0,
                "comments": [
                    {"cid": "7000000000000009002", "aweme_id": aid, "text": "热门2", "reply_comment_total": 0, "user": {"nickname": "测试用户B"}},
                ],
            })
            net.comment_list_meta.append({"aweme_id": aid, "cursor": "1"})
            return {"ok": True, "moved": True, "reached_edge": False}

        def fake_reset(cdp):
            call_order.append("reset_scroll_top")
            return {"reset": True, "method": "sidebar_scrollTop_0", "top_before": 620, "top_after": 0}

        def fake_expand(cdp, net_arg, budget, target_comments, max_threads=5, replies_of=""):
            call_order.append("expand_replies")
            return {"clicked": 1, "matched_cids": ["7000000000000009001"]}

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasArticleDom" in expr:
                return {"url": note_url, "ready_state": "complete", "has_note_detail": True}
            if "hasCaptchaText" in expr:
                return {"url": note_url, "title": "分页重置测试 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "visibleLoginModal": False, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if expr == "location.href":
                return note_url
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 2, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        args = argparse.Namespace(target=aid, limit=2, with_replies=True, max_reply_threads=5, replies_of="", sort="hot", keep_page=False)
        with mock.patch.object(dread, "_open_note_comments_tab", return_value={"clicked": True, "label": "评论(20)"}), \
             mock.patch.object(dread, "_scroll_visible_comment_list", side_effect=fake_scroll), \
             mock.patch.object(dread, "_reset_visible_comment_list_scroll_top", side_effect=fake_reset), \
             mock.patch.object(dread, "_find_and_click_expand_reply_buttons", side_effect=fake_expand), \
             mock.patch.object(dread.time, "sleep", return_value=None):
            res, code = dread._read_comments_on_page(fake_cdp, net, args, note_url, aid, budget, t0=1000.0)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(call_order, ["scroll_down", "reset_scroll_top", "expand_replies"])
        self.assertEqual(res["meta"]["reply_expand"]["scroll_reset"]["method"], "sidebar_scrollTop_0")

    def test_item4_meta_detect_never_leaks_raw_detail_obj_in_comments_or_read(self):
        aid = "7000000000000000027"
        raw_detail = {
            "aweme_id": aid,
            "aweme_type": 163,
            "create_time": 1700000000,
            "desc": "防泄露测试",
            "author": {
                "nickname": "示例作者",
                "sec_uid": "MS4wLjAB_author",
                "unique_id": "demo_handle",
                "follower_count": 12345,
            },
            "statistics": {
                "digg_count": 500,
                "comment_count": 25,
                "collect_count": 88,
                "share_count": 12,
            },
            "article_info": {
                "article_title": "防泄露长文标题",
                "article_content": json.dumps({"markdown": "正文第一段。\n\n正文第二段。"}, ensure_ascii=False),
            },
            "huge_secret_blob": "X" * 4096,
        }
        detect_raw = {
            "detected_type": "article",
            "reason": "xhr_article",
            "url": f"https://www.douyin.com/article/{aid}",
            "aweme_id": aid,
            "detail_obj": raw_detail,
            "dom_probe": {"has_article_dom": True},
            "early_safety": None,
            "ticks": 2,
        }
        summary = dread._summarize_detect_info(detect_raw)
        self.assertEqual(set(summary.keys()), {"detected_type", "reason", "url", "aweme_id", "has_detail", "ticks"})
        self.assertTrue(summary["has_detail"])
        self.assertNotIn("detail_obj", summary)
        self.assertNotIn("huge_secret_blob", json.dumps(summary, ensure_ascii=False))

        # End-to-end check on _read_article_on_page & _read_comments_on_page serialized JSON
        article_url = f"https://www.douyin.com/article/{aid}"
        budget = dread.ReadBudget(timeout_s=20.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()
        net.comment_lists.append({
            "status_code": 0, "total": 1, "cursor": 1, "has_more": 0,
            "comments": [{"cid": "7000000000000009101", "aweme_id": aid, "text": "好文", "user": {"nickname": "测试用户A"}}],
        })
        net.comment_list_meta.append({"aweme_id": aid, "cursor": "0"})

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasCaptchaText" in expr:
                return {"url": article_url, "title": "防泄露长文标题 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "visibleLoginModal": False, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": None, "has_pause_cls": None, "media": [], "autoplay_exists": False}
            if expr == "location.href":
                return article_url
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 1, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        args_art = argparse.Namespace(target=aid, out_dir=tempfile.gettempdir(), keep_page=False, comments_limit=5, capture_images=False)
        with mock.patch.object(dread.cdpmod, "scroll_to_comment_section", return_value={"scrolled": True}):
            res_art, code_art = dread._read_article_on_page(
                fake_cdp, net, args_art, article_url, aid, budget, t0=1000.0,
                detail_obj=raw_detail, detect_info=detect_raw,
            )
        self.assertEqual(code_art, 0)
        dumped_art = json.dumps(res_art, ensure_ascii=False)
        self.assertNotIn("detail_obj", dumped_art)
        self.assertNotIn("huge_secret_blob", dumped_art)
        self.assertTrue(res_art["meta"]["detect"]["has_detail"])
        # Item 9 stats & author metadata surfaced at top level!
        self.assertEqual(res_art["digg_count"], 500)
        self.assertEqual(res_art["comment_count"], 25)
        self.assertEqual(res_art["collect_count"], 88)
        self.assertEqual(res_art["share_count"], 12)
        self.assertEqual(res_art["create_time_ts"], 1700000000)
        self.assertTrue(len(res_art["create_time"]) >= 10)
        self.assertEqual(res_art["author_sec_uid"], "MS4wLjAB_author")
        self.assertEqual(res_art["author_unique_id"], "demo_handle")
        self.assertEqual(res_art["author_follower_count"], 12345)

        args_comm = argparse.Namespace(target=aid, limit=10, with_replies=False, max_reply_threads=5, replies_of="", sort="hot", keep_page=False)
        with mock.patch.object(dread, "_detect_work_on_page", return_value=detect_raw), \
             mock.patch.object(dread.cdpmod, "scroll_to_comment_section", return_value={"scrolled": True}):
            res_comm, code_comm = dread._read_comments_on_page(fake_cdp, net, args_comm, article_url, aid, budget, t0=1000.0)
        self.assertEqual(code_comm, 0)
        dumped_comm = json.dumps(res_comm, ensure_ascii=False)
        self.assertNotIn("detail_obj", dumped_comm)
        self.assertNotIn("huge_secret_blob", dumped_comm)
        self.assertEqual(res_comm["meta"]["detect"]["ticks"], 2)

    def test_item9_extract_work_stats_unit_and_fallbacks(self):
        # Full detail_obj
        stats = dread._extract_work_stats({
            "create_time": 1700000000,
            "author": {"sec_uid": "sec_1", "unique_id": "", "short_id": "998877", "mplatform_followers_count": 4321},
            "statistics": {"digg_count": 100, "comment_count": 20, "collect_count": 30, "share_count": 5},
        })
        self.assertEqual(stats["digg_count"], 100)
        self.assertEqual(stats["comment_count"], 20)
        self.assertEqual(stats["collect_count"], 30)
        self.assertEqual(stats["share_count"], 5)
        self.assertEqual(stats["author_sec_uid"], "sec_1")
        self.assertEqual(stats["author_unique_id"], "998877")
        self.assertEqual(stats["author_follower_count"], 4321)
        self.assertEqual(stats["create_time_ts"], 1700000000)

        # Missing detail_obj -> clean None stats & fallback publish_time / xhr_total
        stats_empty = dread._extract_work_stats(
            None,
            publish_time_fallback="发布时间：2026-06-01 10:00",
            comments_meta={"xhr_total": 7},
        )
        self.assertIsNone(stats_empty["digg_count"])
        self.assertEqual(stats_empty["comment_count"], 7)
        self.assertIsNone(stats_empty["author_follower_count"])
        self.assertEqual(stats_empty["create_time"], "2026-06-01 10:00")
        self.assertEqual(stats_empty["create_time_ts"], 0)


class TestCliSubparsersAndHelpers(unittest.TestCase):
    def test_register_read_subparsers_and_alias(self):
        p = argparse.ArgumentParser()
        sub = p.add_subparsers(dest="cmd", required=True)
        p_read, p_comments = dread.register_read_subparsers(sub)
        self.assertIsInstance(p_read, argparse.ArgumentParser)
        self.assertIsInstance(p_comments, argparse.ArgumentParser)

        # Parse `read` with new flags
        ns_r = p.parse_args([
            "read", "7000000000000000001",
            "--type", "article",
            "--comments-only",
            "--capture-images",
            "--timeout", "30",
            "--heartbeat", "3",
            "--no-lock",
        ])
        self.assertEqual(ns_r.cmd, "read")
        self.assertEqual(ns_r.kind, "article")
        self.assertTrue(ns_r.comments_only)
        self.assertTrue(ns_r.capture_images)
        self.assertEqual(ns_r.timeout, 30.0)
        self.assertEqual(ns_r.heartbeat, 3.0)

        # Parse `comments` with all flags
        ns_c = p.parse_args([
            "comments", "7000000000000000002",
            "--limit", "50",
            "--with-replies",
            "--max-reply-threads", "8",
            "--replies-of", "7000000000000001001",
            "--sort", "time",
            "--keep-page",
            "--timeout", "20",
            "--heartbeat", "0",
            "--no-lock",
        ])
        self.assertEqual(ns_c.cmd, "comments")
        self.assertEqual(ns_c.limit, 50)
        self.assertTrue(ns_c.with_replies)
        self.assertEqual(ns_c.max_reply_threads, 8)
        self.assertEqual(ns_c.replies_of, "7000000000000001001")
        self.assertEqual(ns_c.sort, "time")
        self.assertTrue(ns_c.keep_page)
        self.assertEqual(ns_c.timeout, 20.0)
        self.assertEqual(ns_c.heartbeat, 0.0)

        # Backward-compatible alias register_read_subparser also registers both
        p2 = argparse.ArgumentParser()
        sub2 = p2.add_subparsers(dest="cmd", required=True)
        p_read2 = dread.register_read_subparser(sub2)
        self.assertIsInstance(p_read2, argparse.ArgumentParser)
        ns_c2 = p2.parse_args(["comments", "7000000000000000002"])
        self.assertEqual(ns_c2.cmd, "comments")
        self.assertEqual(ns_c2.limit, 20)

    def test_plan_video_timestamps(self):
        plan_short, pol_short = dread.plan_video_timestamps(15.0)
        self.assertEqual(pol_short["planned"], 3)
        self.assertEqual([x["segment"] for x in plan_short], ["start", "middle", "end"])

        plan_long, pol_long = dread.plan_video_timestamps(120.0)
        self.assertEqual(pol_long["planned"], 7)
        self.assertEqual(plan_long[0]["segment"], "start")
        self.assertEqual(plan_long[-1]["segment"], "end")

    def test_prepare_out_dir_article_fixed_names(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            (td / "article_01.jpg").write_bytes(b"old")
            (td / "keep.jpg").write_bytes(b"keep")
            info = dread.prepare_out_dir(td, "article_7000000000000000001", fixed_names=True, no_cleanup=True)
            self.assertEqual(info["removed_current_stale"], 1)
            self.assertFalse((td / "article_01.jpg").exists())
            self.assertTrue((td / "keep.jpg").exists())


def _make_minimal_jpeg_sof0(width: int, height: int) -> bytes:
    """Build a minimal valid JPEG header containing SOF0 dimensions (>=2048B) for offline pure-Python tests."""
    sof_payload = bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big") + bytes([1, 1, 0x11, 0])
    sof_len = (len(sof_payload) + 2).to_bytes(2, "big")
    return b"\xff\xd8\xff\xc0" + sof_len + sof_payload + b"\xff\xd9" + (b"\x00" * 2500)


class _FakeHTTPResponse:
    """Minimal context-manager HTTP response stub for offline urllib caption tests."""

    def __init__(self, body: bytes, content_length: int | None = None) -> None:
        self._buf = io.BytesIO(body)
        self.headers = {} if content_length is None else {"Content-Length": str(content_length)}

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._buf.close()
        return False


class TestPhase3CaptionsAndChapters(unittest.TestCase):
    def test_parse_vtt_and_srt_captions(self):
        vtt = (
            "\ufeffWEBVTT\n"
            "Kind: captions\n"
            "Language: zh-CN\n\n"
            "NOTE editorial comment to ignore\n\n"
            "00:00:00.500 --> 00:00:02.800 align:start position:0%\n"
            "<c>大家好</c>，欢迎收看 &amp; 测试\n\n"
            "00:03.100 --> 00:05.250\n"
            "{\\an8}短时间戳\n"
            "第二行内容\n"
        )
        segs_vtt = dread.parse_vtt_or_srt(vtt)
        self.assertEqual(len(segs_vtt), 2)
        self.assertEqual(segs_vtt[0], {"start": 0.5, "end": 2.8, "text": "大家好，欢迎收看 & 测试"})
        self.assertEqual(segs_vtt[1], {"start": 3.1, "end": 5.25, "text": "短时间戳 第二行内容"})

        # SRT with comma decimals and adjacent cue without blank line
        srt = (
            "1\r\n"
            "00:00:01,200 --> 00:00:03,400\r\n"
            "第一句台词\r\n"
            "2\r\n"
            "00:00:04,000 --> 00:00:06,500\r\n"
            "第二句台词\r\n"
        )
        segs_srt = dread.parse_caption_content(srt, fmt_hint="srt")
        self.assertEqual(len(segs_srt), 2)
        self.assertEqual(segs_srt[0]["start"], 1.2)
        self.assertEqual(segs_srt[0]["end"], 3.4)
        self.assertEqual(segs_srt[0]["text"], "第一句台词")
        self.assertEqual(segs_srt[1]["start"], 4.0)
        self.assertEqual(segs_srt[1]["text"], "第二句台词")

    def test_parse_json_captions_utterances_ms_and_sec(self):
        # Standard ByteDance/Douyin JSON utterances (millisecond ints)
        payload_ms = json.dumps({
            "utterances": [
                {"start_time": 0, "end_time": 1800, "text": "开场介绍"},
                {"start_time": 2100, "end_time": 4500, "words": [{"text": "核心"}, {"text": "要点"}]},
                {"start_time": 5000, "end_time": 6000, "text": "   "},
            ]
        }, ensure_ascii=False)
        segs = dread.parse_caption_content(payload_ms, fmt_hint="json")
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0], {"start": 0.0, "end": 1.8, "text": "开场介绍"})
        self.assertEqual(segs[1], {"start": 2.1, "end": 4.5, "text": "核心要点"})

        # Fractional seconds shape
        payload_sec = json.dumps({
            "utterances": [
                {"start_time": 0.5, "end_time": 2.25, "text": "第一段"},
            ]
        }, ensure_ascii=False)
        segs_sec = dread.parse_json_captions(payload_sec)
        self.assertEqual(segs_sec, [{"start": 0.5, "end": 2.25, "text": "第一段"}])

    def test_extract_caption_tracks_and_fetch_caps(self):
        detail = {
            "video": {
                "cla_info": {
                    "original_language_info": {"lang": "zh-Hans"},
                    "caption_infos": [
                        {
                            "lang": "en",
                            "caption_format": "webvtt",
                            "UrlList": ["https://cdn.example.com/en.vtt"],
                            "is_auto_generated": True,
                        },
                        {
                            "lang": "zh-Hans",
                            "caption_format": "webvtt",
                            "url_list": ["https://cdn.example.com/zh.vtt"],
                            "is_original_caption": True,
                        },
                    ],
                }
            },
            "subtitle_infos": [
                {"LanguageCodeName": "ja", "Format": "srt", "Url": "https://cdn.example.com/ja.srt"},
                {"LanguageCodeName": "bad", "url": "file:///etc/passwd"},
            ],
        }
        tracks = dread.extract_caption_tracks(detail)
        # Original zh-Hans prioritized first; file:// rejected
        self.assertEqual(len(tracks), 3)
        self.assertEqual(tracks[0]["language"], "zh-Hans")
        self.assertEqual(tracks[0]["urls"], ["https://cdn.example.com/zh.vtt"])
        self.assertEqual(tracks[1]["language"], "ja")
        self.assertEqual(tracks[2]["language"], "en")

        # Hard cap: reject >512KB caption payloads cleanly
        oversized = b"A" * (dread.CAPTION_MAX_BYTES + 10)
        with mock.patch.object(dread.urllib.request, "urlopen", return_value=_FakeHTTPResponse(oversized)):
            with self.assertRaises(ValueError) as ctx:
                dread._fetch_caption_text("https://cdn.example.com/huge.vtt")
        self.assertEqual(str(ctx.exception), "caption_too_large")

        # Non-HTTP URL rejected before opening network
        with self.assertRaises(ValueError):
            dread._fetch_caption_text("file:///tmp/secret.vtt")

        # fetch_xhr_transcript succeeds on zh track with browser UA and timeout <=5s
        vtt_bytes = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n今天演示树莓派部署\n".encode("utf-8")
        captured_reqs = []

        def fake_urlopen(req, timeout=5.0):
            captured_reqs.append((req, timeout))
            return _FakeHTTPResponse(vtt_bytes, content_length=len(vtt_bytes))

        with mock.patch.object(dread.urllib.request, "urlopen", side_effect=fake_urlopen):
            tr = dread.fetch_xhr_transcript(detail, user_agent="TestUA/1.0")

        self.assertEqual(tr["source"], "xhr_caption")
        self.assertEqual(tr["language"], "zh-Hans")
        self.assertEqual(tr["text"], "今天演示树莓派部署")
        self.assertEqual(len(tr["segments"]), 1)
        self.assertEqual(captured_reqs[0][0].full_url, "https://cdn.example.com/zh.vtt")
        self.assertEqual(captured_reqs[0][0].get_header("User-agent"), "TestUA/1.0")
        self.assertLessEqual(captured_reqs[0][1], 5.0)

        # Zero network calls when no caption tracks exist (standard Douyin CN)
        with mock.patch.object(dread.urllib.request, "urlopen") as m_open:
            tr_empty = dread.fetch_xhr_transcript({"aweme_id": "7000000000000000001", "desc": "普通视频"})
        self.assertEqual(m_open.call_count, 0)
        self.assertEqual(tr_empty, {"source": "none", "language": "", "text": "", "segments": []})

    def test_extract_chapters_and_metadata_douyin_cn_fields(self):
        # Case 1: chapter_list null, populated recommend_chapter_info (verified live in #5) + stickers
        detail_rec = {
            "duration": 180000,  # 180s
            "desc": "视频主文案 #技术",
            "caption": "视频简洁文案",
            "chapter_abstract": "",
            "chapter_list": None,
            "recommend_chapter_info": {
                "chapter_abstract": "AI 自动生成的全片核心摘要。",
                "recommend_chapter_list": [
                    {"desc": "开场背景", "detail": "介绍硬件环境", "timestamp": 0},
                    {"desc": "实战步骤", "detail": "配置轻量工具链", "timestamp": 45000},
                    {"desc": "效果复盘", "detail": "内存占用表现", "timestamp": 120000},
                ],
            },
            "interaction_stickers": [
                {"text_info": json.dumps({"text": "置顶贴纸提示"}, ensure_ascii=False)},
                {"vote_info": {"question": "你用哪款开发板？", "options": [{"option_text": "Pi 5"}, {"option_text": "迷你主机"}]}},
            ],
        }
        meta = dread.extract_chapters_and_metadata(detail_rec)
        self.assertEqual(meta["chapter_abstract"], "AI 自动生成的全片核心摘要。")
        self.assertEqual(meta["chapter_source"], "recommend_chapter_info")
        self.assertEqual(len(meta["chapters"]), 3)
        # Millisecond timestamps cleanly normalized to seconds
        self.assertEqual([c["timestamp_sec"] for c in meta["chapters"]], [0.0, 45.0, 120.0])
        self.assertEqual(meta["chapters"][1]["desc"], "实战步骤")
        self.assertEqual(meta["caption"], "视频简洁文案")
        self.assertIn("置顶贴纸提示", meta["sticker_texts"])
        self.assertIn("你用哪款开发板？", meta["sticker_texts"])
        self.assertIn("Pi 5", meta["sticker_texts"])

        # Case 2: direct chapter_list with second timestamps takes precedence over recommend_chapter_info
        detail_direct = {
            "duration": 90000,
            "chapter_abstract": "作者手写摘要",
            "chapter_list": [
                {"desc": "第一幕", "detail": "开场", "timestamp": 0},
                {"desc": "第二幕", "detail": "结尾", "timestamp": 50},
            ],
            "recommend_chapter_info": {
                "chapter_abstract": "推荐摘要",
                "recommend_chapter_list": [{"desc": "忽略", "detail": "", "timestamp": 10}],
            },
        }
        meta2 = dread.extract_chapters_and_metadata(detail_direct)
        self.assertEqual(meta2["chapter_abstract"], "作者手写摘要")
        self.assertEqual(meta2["chapter_source"], "chapter_list")
        self.assertEqual([c["timestamp_sec"] for c in meta2["chapters"]], [0.0, 50.0])


class TestPhase3StoryboardAndAudio(unittest.TestCase):
    def test_compute_storyboard_grid_all_ranges_and_explicit(self):
        self.assertIsNone(dread.compute_storyboard_grid(0, "auto"))
        self.assertIsNone(dread.compute_storyboard_grid(1, "auto"))
        self.assertIsNone(dread.compute_storyboard_grid(6, "off"))
        self.assertEqual(dread.compute_storyboard_grid(2, "auto"), (2, 2))
        self.assertEqual(dread.compute_storyboard_grid(4, "auto"), (2, 2))
        self.assertEqual(dread.compute_storyboard_grid(5, "auto"), (3, 2))
        self.assertEqual(dread.compute_storyboard_grid(6, "auto"), (3, 2))
        self.assertEqual(dread.compute_storyboard_grid(7, "auto"), (3, 3))
        self.assertEqual(dread.compute_storyboard_grid(9, "auto"), (3, 3))
        self.assertEqual(dread.compute_storyboard_grid(10, "auto"), (4, 3))
        self.assertEqual(dread.compute_storyboard_grid(12, "auto"), (4, 3))
        self.assertEqual(dread.compute_storyboard_grid(13, "auto"), (4, 4))
        self.assertEqual(dread.compute_storyboard_grid(16, "auto"), (4, 4))
        self.assertEqual(dread.compute_storyboard_grid(17, "auto"), (5, 4))
        self.assertEqual(dread.compute_storyboard_grid(20, "auto"), (5, 4))
        # Explicit modes
        self.assertEqual(dread.compute_storyboard_grid(6, "2x3"), (2, 3))
        self.assertEqual(dread.compute_storyboard_grid(9, "3x3"), (3, 3))
        self.assertEqual(dread.compute_storyboard_grid(12, "4x3"), (4, 3))
        with self.assertRaises(ValueError):
            dread.compute_storyboard_grid(6, "invalid")

    def test_storyboard_ffmpeg_cmd_and_build_uniform_mixed_and_reencode(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            # Uniform JPEG dimensions -> lightweight concat + -vf tile filter
            frame_entries = []
            for idx in range(1, 7):
                fp = td / f"video_7000000000000000030_{idx:02d}.jpg"
                fp.write_bytes(_make_minimal_jpeg_sof0(720, 1280))
                frame_entries.append({"index": idx, "screenshot_path": str(fp)})

            captured_cmds = []

            def fake_run(cmd, timeout=15.0, capture_output=True):
                captured_cmds.append(cmd)
                out_p = Path(cmd[-1])
                # First pass writes >120KB to verify automatic q8 re-encode pass
                if len(captured_cmds) == 1:
                    out_p.write_bytes(b"\xff\xd8" + (b"\x01" * (dread.STORYBOARD_TARGET_MAX_BYTES + 2048)))
                else:
                    out_p.write_bytes(b"\xff\xd8" + (b"\x02" * 40960))
                return mock.MagicMock(returncode=0, stderr=b"")

            with mock.patch.object(dread.subprocess, "run", side_effect=fake_run):
                sb = dread._build_video_storyboard(
                    frame_entries, td, "7000000000000000030", mode="auto"
                )

            self.assertEqual(sb["grid"], "3x2")
            self.assertEqual(sb["path"], str(td / "storyboard_7000000000000000030.jpg"))
            self.assertTrue(Path(sb["path"]).exists())
            self.assertEqual(sb["bytes"], 40962)
            # Verify primary ffmpeg command matches Pi-verified tile filter & -threads 2 -q:v 5
            cmd0 = captured_cmds[0]
            self.assertIn("-threads", cmd0)
            self.assertEqual(cmd0[cmd0.index("-threads") + 1], "2")
            self.assertIn("-vf", cmd0)
            vf_arg = cmd0[cmd0.index("-vf") + 1]
            self.assertIn("scale=320:-2:force_original_aspect_ratio=decrease", vf_arg)
            self.assertIn("pad=320:ceil(ih/2)*2:(ow-iw)/2:(oh-ih)/2", vf_arg)
            self.assertIn("tile=3x2", vf_arg)
            self.assertEqual(cmd0[cmd0.index("-q:v") + 1], "5")
            # Second re-encode pass used -q:v 8
            self.assertEqual(len(captured_cmds), 2)
            self.assertEqual(captured_cmds[1][captured_cmds[1].index("-q:v") + 1], "8")
            # Temp concat list cleaned up
            self.assertFalse((td / ".storyboard_7000000000000000030.ffconcat.txt").exists())

            # Mixed JPEG dimensions -> filter_complex normalizes cell sizes before concat+tile
            f_a = td / "mix_1.jpg"
            f_b = td / "mix_2.jpg"
            f_a.write_bytes(_make_minimal_jpeg_sof0(600, 800))
            f_b.write_bytes(_make_minimal_jpeg_sof0(1080, 1920))
            mix_cmds = []

            def fake_run_mix(cmd, timeout=15.0, capture_output=True):
                mix_cmds.append(cmd)
                Path(cmd[-1]).write_bytes(b"\xff\xd8" + (b"\x03" * 8192))
                return mock.MagicMock(returncode=0, stderr=b"")

            with mock.patch.object(dread.subprocess, "run", side_effect=fake_run_mix):
                sb_mix = dread._build_video_storyboard(
                    [{"screenshot_path": str(f_a)}, {"screenshot_path": str(f_b)}],
                    td,
                    "7000000000000000031",
                    mode="auto",
                )
            self.assertEqual(sb_mix["grid"], "2x2")
            self.assertEqual(len(mix_cmds), 1)
            self.assertIn("-filter_complex", mix_cmds[0])
            self.assertIn("tile=2x2", mix_cmds[0][mix_cmds[0].index("-filter_complex") + 1])

    def test_collect_audio_urls_priority_and_original_sound_gating(self):
        # 1. All 3 tiers present with is_original_sound=True
        detail_orig = {
            "video": {
                "bit_rate_audio": [
                    {
                        "audio_meta": {
                            "url_list": {
                                "main_url": "https://cdn.example.com/dash_main.m4a",
                                "backup_url": "https://cdn.example.com/dash_backup.m4a",
                                "fallback_url": "https://cdn.example.com/dash_fallback.m4a",
                            }
                        }
                    }
                ],
                "play_addr": {"url_list": ["https://cdn.example.com/muxed.mp4"]},
            },
            "music": {
                "is_original_sound": True,
                "play_url": {"url_list": ["https://cdn.example.com/orig_sound.mp3"]},
            },
        }
        dom_v = {"current_src": "blob:https://www.douyin.com/abc", "sources": ["https://cdn.example.com/dom_fallback.mp4"]}
        urls = dread._collect_audio_urls(detail_orig, dom_v)
        self.assertEqual(
            urls,
            [
                ("https://cdn.example.com/dash_main.m4a", "dash_audio"),
                ("https://cdn.example.com/dash_backup.m4a", "dash_audio"),
                ("https://cdn.example.com/dash_fallback.m4a", "dash_audio"),
                ("https://cdn.example.com/orig_sound.mp3", "original_music"),
                ("https://cdn.example.com/muxed.mp4", "muxed_video"),
                ("https://cdn.example.com/dom_fallback.mp4", "muxed_video"),
            ],
        )

        # 2. BGM track (is_original_sound=False or missing) MUST be excluded!
        detail_bgm = {
            "video": {"play_addr": {"url_list": ["https://cdn.example.com/muxed_only.mp4"]}},
            "music": {
                "is_original_sound": False,
                "play_url": {"url_list": ["https://cdn.example.com/bgm_do_not_use.mp3"]},
            },
        }
        urls_bgm = dread._collect_audio_urls(detail_bgm, {})
        self.assertEqual(urls_bgm, [("https://cdn.example.com/muxed_only.mp4", "muxed_video")])

        # Non-bool truthy (e.g. 1 or "true") also excluded by strict `is True` check
        detail_bgm_int = {
            "music": {"is_original_sound": 1, "play_url": {"url_list": ["https://cdn.example.com/bgm2.mp3"]}},
        }
        self.assertEqual(dread._collect_audio_urls(detail_bgm_int, {}), [])

    def test_ffmpeg_extract_audio_libopus_and_libmp3lame_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            cands = [
                ("https://cdn.example.com/dash_main.m4a", "dash_audio"),
                ("https://cdn.example.com/muxed.mp4", "muxed_video"),
            ]

            # 1. Primary libopus succeeds -> .ogg
            cmds_opus = []

            def fake_opus_ok(cmd, timeout=20.0, capture_output=True):
                cmds_opus.append(cmd)
                Path(cmd[-1]).write_bytes(b"OggS" + (b"\x11" * 4096))
                return mock.MagicMock(returncode=0, stderr=b"")

            with mock.patch.object(dread.subprocess, "run", side_effect=fake_opus_ok):
                res = dread._ffmpeg_extract_audio(
                    cands, td, "7000000000000000040", "UA/1.0", max_sec=180, duration_hint=240.0
                )
            self.assertEqual(res["codec"], "libopus")
            self.assertEqual(res["source_kind"], "dash_audio")
            self.assertEqual(res["duration_sec"], 180.0)
            self.assertEqual(res["skipped_reason"], "")
            self.assertTrue(res["path"].endswith("audio_7000000000000000040.ogg"))
            self.assertEqual(res["bytes"], 4100)
            cmd = cmds_opus[0]
            self.assertIn("-vn", cmd)
            self.assertEqual(cmd[cmd.index("-ac") + 1], "1")
            self.assertEqual(cmd[cmd.index("-ar") + 1], "16000")
            self.assertEqual(cmd[cmd.index("-t") + 1], "180")
            self.assertEqual(cmd[cmd.index("-threads") + 1], "2")
            self.assertEqual(cmd[cmd.index("-c:a") + 1], "libopus")
            self.assertEqual(cmd[cmd.index("-b:a") + 1], "24k")
            hdrs = cmd[cmd.index("-headers") + 1]
            self.assertIn("Referer: https://www.douyin.com/", hdrs)
            self.assertIn("User-Agent: UA/1.0", hdrs)

            # 2. libopus unsupported -> automatic fallback to libmp3lame (.mp3) on same URL
            cmds_fb = []

            def fake_mp3_fallback(cmd, timeout=20.0, capture_output=True):
                cmds_fb.append(cmd)
                if "libopus" in cmd:
                    return mock.MagicMock(returncode=1, stderr=b"Unknown encoder 'libopus'")
                Path(cmd[-1]).write_bytes(b"ID3" + (b"\x22" * 3000))
                return mock.MagicMock(returncode=0, stderr=b"")

            with mock.patch.object(dread.subprocess, "run", side_effect=fake_mp3_fallback):
                res_mp3 = dread._ffmpeg_extract_audio(
                    cands, td, "7000000000000000041", "UA/1.0", max_sec=300, duration_hint=45.0
                )
            self.assertEqual(len(cmds_fb), 2)
            self.assertEqual(res_mp3["codec"], "libmp3lame")
            self.assertEqual(res_mp3["source_kind"], "dash_audio")
            self.assertEqual(res_mp3["duration_sec"], 45.0)
            self.assertTrue(res_mp3["path"].endswith("audio_7000000000000000041.mp3"))

            # 3. HTTP 403 on URL 1 skips straight to URL 2 with libopus
            cmds_net = []

            def fake_403_then_ok(cmd, timeout=20.0, capture_output=True):
                cmds_net.append(cmd)
                if any("dash_main.m4a" in arg for arg in cmd):
                    return mock.MagicMock(returncode=1, stderr=b"HTTP error 403 Forbidden")
                Path(cmd[-1]).write_bytes(b"OggS" + (b"\x33" * 2048))
                return mock.MagicMock(returncode=0, stderr=b"")

            with mock.patch.object(dread.subprocess, "run", side_effect=fake_403_then_ok):
                res_net = dread._ffmpeg_extract_audio(
                    cands, td, "7000000000000000042", "UA/1.0", max_sec=300, duration_hint=30.0
                )
            self.assertEqual(len(cmds_net), 2)
            self.assertEqual(res_net["codec"], "libopus")
            self.assertEqual(res_net["source_kind"], "muxed_video")

            # 4. Short video duration_hint caps ffmpeg -t (prevents 300s full background music downloads)
            cmds_short = []

            def fake_short_ok(cmd, timeout=20.0, capture_output=True):
                cmds_short.append(cmd)
                Path(cmd[-1]).write_bytes(b"OggS" + (b"\x44" * 1024))
                return mock.MagicMock(returncode=0, stderr=b"")

            with mock.patch.object(dread.subprocess, "run", side_effect=fake_short_ok):
                res_short = dread._ffmpeg_extract_audio(
                    [("https://cdn.example.com/song.mp3", "original_music")],
                    td, "7000000000000000043", "UA/1.0", max_sec=300, duration_hint=10.29,
                )
            self.assertEqual(res_short["duration_sec"], 10.29)
            self.assertEqual(cmds_short[0][cmds_short[0].index("-t") + 1], "12")


class TestPhase3VideoIntegrationCleanupAndCli(unittest.TestCase):
    def _run_mocked_video(
        self,
        tmpdir: str,
        detail_obj: dict,
        storyboard: str = "off",
        audio: str = "off",
        audio_max_sec: int = 300,
        caption_bytes: bytes | None = None,
    ):
        aid = detail_obj["aweme_id"]
        video_url = f"https://www.douyin.com/video/{aid}"
        budget = dread.ReadBudget(timeout_s=30.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "vOk" in expr:
                return {"url": video_url, "vOk": True}
            if "hasCaptchaText" in expr:
                return {"url": video_url, "title": "测试视频 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if "current_src" in expr:
                return {"ua": "TestBrowser/1.0", "page_title": "测试视频 - 抖音", "desc": detail_obj.get("desc", ""), "author": "示例作者", "duration": 18.0, "vw": 720, "vh": 1280, "current_src": "", "sources": []}
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 0, "empty_hint": True, "restricted_text": "", "panel_text": "", "items": []}
            if expr == "location.href":
                return video_url
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        def fake_capture(path, quality=82, clip=None):
            p = Path(path)
            p.write_bytes(_make_minimal_jpeg_sof0(720, 1280))
            return {"screenshot_path": str(p), "bytes": p.stat().st_size, "sha256": f"h_{p.name}"}

        fake_cdp.capture_jpeg.side_effect = fake_capture

        def fake_seek(cdp, ts, prev_grid=None, timeout=14.0):
            return {
                "ok": True,
                "actual_t": ts,
                "luma_mean": 75.0,
                "non_zero_pct": 90.0,
                "stale_frame": False,
                "grid": [int(ts * 10)] * 576,
                "rect": {"x": 0, "y": 0, "width": 500, "height": 800},
            }

        def fake_ffmpeg_run(cmd, timeout=20.0, capture_output=True):
            out_p = Path(cmd[-1])
            if out_p.suffix == ".jpg":
                out_p.write_bytes(b"\xff\xd8" + (b"\x01" * 16384))
            else:
                out_p.write_bytes(b"OggS" + (b"\x02" * 8192))
            return mock.MagicMock(returncode=0, stderr=b"")

        args = argparse.Namespace(
            target=aid,
            out_dir=tmpdir,
            quality=82,
            clip="player",
            frames=0,
            max_frames=12,
            comments_limit=5,
            fixed_names=False,
            clean_before=False,
            no_cleanup=True,
            keep_page=False,
            storyboard=storyboard,
            audio=audio,
            audio_max_sec=audio_max_sec,
        )

        urlopen_cm = (
            mock.patch.object(
                dread.urllib.request,
                "urlopen",
                side_effect=lambda req, timeout=5.0: _FakeHTTPResponse(caption_bytes),
            )
            if caption_bytes is not None
            else mock.patch.object(dread.urllib.request, "urlopen", side_effect=AssertionError("unexpected urlopen"))
        )

        with urlopen_cm, \
             mock.patch.object(dread, "_browser_seek_and_check", side_effect=fake_seek), \
             mock.patch.object(dread.cdpmod, "reset_page_scroll_top", return_value=None), \
             mock.patch.object(dread.cdpmod, "scroll_to_comment_section", return_value={"scrolled": True}), \
             mock.patch.object(dread.subprocess, "run", side_effect=fake_ffmpeg_run) as mock_run, \
             mock.patch.object(dread.time, "sleep", return_value=None):
            res, code = dread._read_video_on_page(
                fake_cdp, net, args, video_url, aid, budget, t0=1000.0, detail_obj=detail_obj
            )
        return res, code, mock_run

    def test_video_audio_auto_skips_when_xhr_caption_present_and_builds_storyboard(self):
        detail = {
            "aweme_id": "7000000000000000050",
            "desc": "有字幕视频",
            "duration": 18000,
            "author": {"nickname": "示例作者", "sec_uid": "sec_a"},
            "video": {
                "cla_info": {
                    "caption_infos": [
                        {"lang": "zh-CN", "caption_format": "webvtt", "url_list": ["https://cdn.example.com/sub.vtt"]}
                    ]
                },
                "bit_rate_audio": [
                    {"audio_meta": {"url_list": {"main_url": "https://cdn.example.com/dash.m4a"}}}
                ],
            },
            "chapter_abstract": "简洁摘要",
        }
        vtt = b"WEBVTT\n\n00:00:00.000 --> 00:00:05.000\nverbatim spoken caption\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            res, code, mock_run = self._run_mocked_video(
                tmpdir, detail, storyboard="auto", audio="auto", caption_bytes=vtt
            )
            self.assertEqual(code, 0)
            self.assertTrue(res["ok"])
            self.assertEqual(res["transcript"]["source"], "xhr_caption")
            self.assertEqual(res["transcript"]["text"], "verbatim spoken caption")
            self.assertEqual(res["chapter_abstract"], "简洁摘要")
            # Storyboard built (3 frames -> 2x2)
            self.assertEqual(res["storyboard_grid"], "2x2")
            self.assertEqual(res["storyboard_path"], str(Path(tmpdir) / "storyboard_7000000000000000050.jpg"))
            self.assertGreater(res["storyboard_bytes"], 0)
            # Audio skipped because xhr_caption already present!
            self.assertIsNone(res["audio"]["path"])
            self.assertEqual(res["audio"]["skipped_reason"], "xhr_caption_present")
            # Only 1 ffmpeg call (storyboard), 0 audio ffmpeg calls!
            self.assertEqual(mock_run.call_count, 1)

            # With --audio always, audio IS extracted even when xhr_caption exists
            res_always, code_always, mock_run2 = self._run_mocked_video(
                tmpdir, detail, storyboard="off", audio="always", caption_bytes=vtt
            )
            self.assertEqual(code_always, 0)
            self.assertEqual(res_always["transcript"]["source"], "xhr_caption")
            self.assertEqual(res_always["audio"]["codec"], "libopus")
            self.assertEqual(res_always["audio"]["source_kind"], "dash_audio")
            self.assertEqual(res_always["audio"]["skipped_reason"], "")
            self.assertEqual(mock_run2.call_count, 1)

    def test_video_audio_auto_extracts_when_only_chapters_no_soft_caption(self):
        detail = {
            "aweme_id": "7000000000000000051",
            "desc": "无软字幕但有章节的视频",
            "caption": "纯文本标题",
            "duration": 18000,
            "author": {"nickname": "示例作者", "sec_uid": "sec_a"},
            "recommend_chapter_info": {
                "chapter_abstract": "章节摘要不等于逐字稿",
                "recommend_chapter_list": [
                    {"desc": "章节一", "detail": "详情一", "timestamp": 0},
                    {"desc": "章节二", "detail": "详情二", "timestamp": 9000},
                ],
            },
            "video": {
                "bit_rate_audio": [
                    {"audio_meta": {"url_list": {"main_url": "https://cdn.example.com/dash51.m4a"}}}
                ],
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            res, code, mock_run = self._run_mocked_video(
                tmpdir, detail, storyboard="2x3", audio="auto", audio_max_sec=120
            )
            self.assertEqual(code, 0)
            self.assertTrue(res["ok"])
            # Transcript MUST stay source="none" (never conflated with chapters!)
            self.assertEqual(res["transcript"]["source"], "none")
            self.assertEqual(res["transcript"]["text"], "")
            self.assertEqual(res["chapter_abstract"], "章节摘要不等于逐字稿")
            self.assertEqual(len(res["chapters"]), 2)
            self.assertEqual(res["caption"], "纯文本标题")
            self.assertEqual(res["storyboard_grid"], "2x3")
            # Audio extracted via dash_audio because no verbatim caption existed
            self.assertEqual(res["audio"]["codec"], "libopus")
            self.assertEqual(res["audio"]["source_kind"], "dash_audio")
            self.assertEqual(res["audio"]["skipped_reason"], "")
            self.assertTrue(Path(res["audio"]["path"]).exists())
            self.assertEqual(mock_run.call_count, 2)

    def test_prepare_out_dir_tracks_and_cleans_storyboard_audio_and_diag(self):
        import os as _os

        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            now = 1_750_000_000.0

            def _touch(name: str, size: int, age_sec: float) -> Path:
                p = td / name
                p.write_bytes(b"x" * size)
                mt = now - age_sec
                _os.utime(p, (mt, mt))
                return p

            # Create 5 older works (frames + storyboard + audio) + 4 diag files + 1 ancient audio (>24h)
            for idx in range(1, 6):
                aid = f"700000000000000010{idx}"
                age = (6 - idx) * 60.0  # idx=1 is oldest (300s), idx=5 is newest (60s)
                _touch(f"video_{aid}_01.jpg", 1024, age)
                _touch(f"storyboard_{aid}.jpg", 2048, age)
                _touch(f"audio_{aid}.ogg", 4096, age)

            # 4 diag files: oldest should be pruned (keep latest 3), never evicting the 4 kept works!
            for d_i in range(1, 5):
                _touch(f"diag_fail_{d_i}.jpg", 512, (5 - d_i) * 10.0)

            # 1 ancient mp3 (> 24h)
            _touch("audio_7000000000000000099.mp3", 2048, dread.AUTO_CLEANUP_MAX_AGE_SEC + 100.0)

            # Also seed stale storyboard & audio for current work being prepared
            cur_id = "7000000000000000200"
            _touch(f"video_{cur_id}_01.jpg", 512, 5.0)
            _touch(f"storyboard_{cur_id}.jpg", 512, 5.0)
            _touch(f"audio_{cur_id}.mp3", 512, 5.0)

            with mock.patch.object(dread, "DEFAULT_OUT_DIR", td), \
                 mock.patch.object(dread.time, "time", return_value=now):
                info = dread.prepare_out_dir(td, f"video_{cur_id}", no_cleanup=False)

            # Current work stale frame + storyboard + audio all removed
            self.assertEqual(info["removed_current_stale"], 3)
            self.assertFalse((td / f"storyboard_{cur_id}.jpg").exists())
            self.assertFalse((td / f"audio_{cur_id}.mp3").exists())
            # Ancient mp3 pruned
            self.assertFalse((td / "audio_7000000000000000099.mp3").exists())
            # Oldest diag pruned, latest 3 kept
            self.assertFalse((td / "diag_fail_1.jpg").exists())
            self.assertTrue((td / "diag_fail_4.jpg").exists())
            # Oldest work (idx=1) pruned completely INCLUDING its storyboard & audio!
            self.assertFalse((td / "video_7000000000000000101_01.jpg").exists())
            self.assertFalse((td / "storyboard_7000000000000000101.jpg").exists())
            self.assertFalse((td / "audio_7000000000000000101.ogg").exists())
            # 4 newest works (idx=2..5) kept intact with their storyboard + audio
            for idx in range(2, 6):
                aid = f"700000000000000010{idx}"
                self.assertTrue((td / f"storyboard_{aid}.jpg").exists())
                self.assertTrue((td / f"audio_{aid}.ogg").exists())

            # Test 30MB byte cap prunes oldest audio/storyboard files too
            _touch("audio_7000000000000000102.ogg", 20000, 200.0)
            with mock.patch.object(dread, "DEFAULT_OUT_DIR", td), \
                 mock.patch.object(dread, "AUTO_CLEANUP_MAX_BYTES", 10000), \
                 mock.patch.object(dread.time, "time", return_value=now):
                dread.prepare_out_dir(td, f"video_{cur_id}", no_cleanup=False)
            remaining_bytes = sum(f.stat().st_size for f in dread._list_managed_artifacts(td))
            self.assertLessEqual(remaining_bytes, 10000)

    def test_fatal_dom_failure_wires_capture_failure_diag(self):
        aid = "7000000000000000060"
        video_url = f"https://www.douyin.com/video/{aid}"
        budget = dread.ReadBudget(timeout_s=20.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "vOk" in expr:
                return {"url": video_url, "vOk": True}
            if "hasCaptchaText" in expr:
                return {"url": video_url, "title": "失败诊断 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if "current_src" in expr:
                # duration=0 -> fatal DOM failure (duration_unknown)
                return {"ua": "UA", "page_title": "失败诊断 - 抖音", "desc": "标题", "author": "作者", "duration": 0, "vw": 0, "vh": 0, "current_src": "", "sources": []}
            if "found_visible_list" in expr:
                return {"found_visible_list": False, "total_dom_items": 0, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        with tempfile.TemporaryDirectory() as tmpdir:
            args = argparse.Namespace(target=aid, out_dir=tmpdir, no_cleanup=True, keep_page=False)
            diag_payload = {"diag_screenshot": str(Path(tmpdir) / "diag_read_video_incomplete.jpg"), "diag_bytes": 4096, "diag_hint": {"aweme_id": aid}}
            with mock.patch.object(dread.cdpmod, "capture_failure_diag", return_value=diag_payload) as m_diag, \
                 mock.patch.object(dread.cdpmod, "scroll_to_comment_section", return_value={"scrolled": True}), \
                 mock.patch.object(dread.time, "sleep", return_value=None):
                res, code = dread._read_video_on_page(fake_cdp, net, args, video_url, aid, budget, t0=1000.0)

        self.assertEqual(code, 4)
        self.assertFalse(res["ok"])
        self.assertIn("duration_unknown", res["missing"])
        self.assertEqual(res["diag_screenshot"], diag_payload["diag_screenshot"])
        self.assertEqual(m_diag.call_count, 1)

    def test_cli_flags_storyboard_and_audio_defaults_and_choices(self):
        # 1. register_read_subparsers (`douyin-ctl.py read`)
        p = argparse.ArgumentParser()
        sub = p.add_subparsers(dest="cmd", required=True)
        dread.register_read_subparsers(sub)

        ns_def = p.parse_args(["read", "7000000000000000001"])
        self.assertEqual(ns_def.storyboard, "off")
        self.assertEqual(ns_def.audio, "off")
        self.assertEqual(ns_def.audio_max_sec, 300)

        ns_custom = p.parse_args([
            "read", "7000000000000000001",
            "--storyboard", "auto",
            "--audio", "auto",
            "--audio-max-sec", "180",
        ])
        self.assertEqual(ns_custom.storyboard, "auto")
        self.assertEqual(ns_custom.audio, "auto")
        self.assertEqual(ns_custom.audio_max_sec, 180)

        # 2. standalone build_parser (`read-video` and `read`)
        bp = dread.build_parser()
        ns_v = bp.parse_args(["read-video", "7000000000000000001", "--storyboard", "4x3", "--audio", "always", "--audio-max-sec", "120"])
        self.assertEqual(ns_v.storyboard, "4x3")
        self.assertEqual(ns_v.audio, "always")
        self.assertEqual(ns_v.audio_max_sec, 120)

        ns_a = bp.parse_args(["read", "7000000000000000001", "--storyboard", "2x3", "--audio", "auto"])
        self.assertEqual(ns_a.storyboard, "2x3")
        self.assertEqual(ns_a.audio, "auto")
        self.assertEqual(ns_a.audio_max_sec, 300)

    def test_comments_scroll_does_not_abort_mid_list_on_tall_image_comments(self):
        """Regression: tall Page-1 comments needing >2 scroll steps to hit bottom sentinel must still load Page 2."""
        aid = "7000000000000000930"
        note_url = f"https://www.douyin.com/note/{aid}"
        budget = dread.ReadBudget(timeout_s=25.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()

        # Page 1: 10 items, total=13, has_more=1
        p1_comments = [
            {
                "cid": f"70000000000000093{i:02d}",
                "aweme_id": aid,
                "text": "" if i % 2 == 1 else f"第一页评论{i}",
                "reply_comment_total": 0,
                "user": {"nickname": f"测试用户{i}", "sec_uid": f"MS4wLjAB_u{i}"},
            }
            for i in range(10)
        ]
        net.comment_lists.append({"status_code": 0, "total": 13, "cursor": 10, "has_more": 1, "comments": p1_comments})
        net.comment_list_meta.append({"aweme_id": aid, "cursor": "0"})

        scroll_calls = {"n": 0}

        def fake_scroll(cdp, delta_y=900):
            scroll_calls["n"] += 1
            if scroll_calls["n"] == 1:
                return {"ok": True, "moved": True, "scroll_top_before": 0, "scroll_top_after": 900, "max_top": 2400, "reached_edge": False}
            if scroll_calls["n"] == 2:
                return {"ok": True, "moved": True, "scroll_top_before": 900, "scroll_top_after": 1800, "max_top": 2400, "reached_edge": False}
            # Round 3 reaches bottom sentinel and triggers Page 2 XHR with @mention comment!
            net.comment_lists.append({
                "status_code": 0,
                "total": 13,
                "cursor": 20,
                "has_more": 0,
                "comments": [
                    {"cid": "7000000000000009310", "aweme_id": aid, "text": "第二页普通评论", "reply_comment_total": 0, "user": {"nickname": "用户十"}},
                    {"cid": "7000000000000009311", "aweme_id": aid, "text": "@测试接收者", "reply_comment_total": 1, "user": {"nickname": "测试艾特者", "sec_uid": "MS4wLjAB_at"}},
                ],
            })
            net.comment_list_meta.append({"aweme_id": aid, "cursor": "10"})
            return {"ok": True, "moved": True, "scroll_top_before": 1800, "scroll_top_after": 2400, "max_top": 2400, "reached_edge": True}

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasArticleDom" in expr:
                return {"url": note_url, "ready_state": "complete", "has_note_detail": True}
            if "hasCaptchaText" in expr:
                return {"url": note_url, "title": "高图评论翻页测试 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "visibleLoginModal": False, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if expr == "location.href":
                return note_url
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 10 + (2 if scroll_calls["n"] >= 3 else 0), "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        args = argparse.Namespace(target=aid, limit=30, with_replies=False, max_reply_threads=5, replies_of="", sort="hot", keep_page=False)
        with mock.patch.object(dread, "_open_note_comments_tab", return_value={"clicked": True, "label": "评论(13)"}), \
             mock.patch.object(dread, "_scroll_visible_comment_list", side_effect=fake_scroll), \
             mock.patch.object(dread.time, "sleep", return_value=None):
            res, code = dread._read_comments_on_page(fake_cdp, net, args, note_url, aid, budget, t0=1000.0)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(scroll_calls["n"], 3)
        self.assertEqual(res["returned_top_level"], 12)
        self.assertFalse(res["has_more"])
        cids = [c["cid"] for c in res["comments"]]
        self.assertIn("7000000000000009311", cids)
        at_c = [c for c in res["comments"] if c["cid"] == "7000000000000009311"][0]
        self.assertEqual(at_c["author"], "测试艾特者")
        self.assertEqual(at_c["reply_count"], 1)

    def test_extract_hot_comments_supplements_missing_dom_fiber_cid(self):
        """Defense-in-depth: Fiber-backed DOM comments absent from XHR are safely merged by exact cid."""
        aid = "7000000000000000935"
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()
        net.comment_lists.append({
            "status_code": 0,
            "total": 2,
            "cursor": 1,
            "has_more": 0,
            "comments": [
                {
                    "cid": "7000000000000009351",
                    "aweme_id": aid,
                    "text": "XHR评论1",
                    "digg_count": 5,
                    "reply_comment_total": 0,
                    "create_time": 1700000100,
                    "ip_label": "北京",
                    "user": {"nickname": "作者甲", "sec_uid": "MS4wLjAB_a1"},
                },
            ],
        })
        net.comment_list_meta.append({"aweme_id": aid, "cursor": "0"})

        dom_snapshot = {
            "found_visible_list": True,
            "total_dom_items": 3,
            "empty_hint": False,
            "restricted_text": "",
            "panel_text": "",
            "items": [
                # Duplicate cid already in XHR -> must NOT overwrite or duplicate
                {
                    "cid": "7000000000000009351",
                    "author": "重复DOM",
                    "sec_uid": "MS4wLjAB_a1",
                    "text": "被忽略",
                    "digg_count": 999,
                    "reply_count": 0,
                    "create_time": 0,
                    "ip_label": "",
                    "is_author": False,
                    "replies": [],
                    "source": "dom_fiber",
                },
                # Missing from XHR but has exact Fiber cid -> MUST be supplemented
                {
                    "cid": "7000000000000009352",
                    "author": "艾特评论者",
                    "sec_uid": "MS4wLjAB_work_owner",
                    "text": "@测试接收者",
                    "digg_count": 1,
                    "reply_count": 2,
                    "create_time": 1700000200,
                    "ip_label": "江苏",
                    "is_author": False,
                    "replies": [],
                    "source": "dom_fiber",
                },
                # Plain DOM item without cid -> must NOT be injected alongside XHR
                {
                    "cid": "",
                    "author": "无cid噪声",
                    "text": "无cid文本",
                    "is_author": False,
                    "replies": [],
                    "source": "dom",
                },
            ],
        }
        detail_obj = {"author": {"sec_uid": "MS4wLjAB_work_owner", "uid": "999"}}
        with mock.patch.object(dread, "_read_dom_comments_snapshot", return_value=dom_snapshot):
            comments, meta = dread.extract_hot_comments(fake_cdp, net, aid, limit=20, detail_obj=detail_obj)

        self.assertEqual(meta["source"], "xhr+dom_fiber")
        self.assertEqual(meta["dom_supplemented_count"], 1)
        self.assertEqual(meta["returned_top_level"], 2)
        self.assertEqual([c["cid"] for c in comments], ["7000000000000009351", "7000000000000009352"])
        self.assertEqual(comments[0]["text"], "XHR评论1")
        self.assertEqual(comments[1]["author"], "艾特评论者")
        self.assertEqual(comments[1]["text"], "@测试接收者")
        self.assertEqual(comments[1]["reply_count"], 2)
        self.assertEqual(comments[1]["ip_label"], "江苏")
        self.assertTrue(comments[1]["is_author"])

        # Pure DOM Fiber fallback when XHR list is empty
        net_empty = dread.NetworkCapture()
        with mock.patch.object(dread, "_read_dom_comments_snapshot", return_value=dom_snapshot):
            dom_only, dom_meta = dread.extract_hot_comments(fake_cdp, net_empty, aid, limit=20, detail_obj=detail_obj)
        self.assertEqual(dom_meta["source"], "dom_fiber")
        self.assertEqual(dom_only[1]["cid"], "7000000000000009352")
        self.assertEqual(dom_only[1]["reply_count"], 2)

    def test_network_capture_skips_preflight_and_offscreen_reply_expand_relocates(self):
        """Regression: CORS Preflight is ignored and offscreen reply-expand re-locates after layout settle."""
        net = dread.NetworkCapture()
        fake_cdp = mock.MagicMock()
        reply_url = "https://www-hj.douyin.com/aweme/v1/web/comment/list/reply/?item_id=7000000000000000940&comment_id=7000000000000009401"
        fake_cdp.events = [
            {"method": "Network.responseReceived", "params": {"requestId": "preflight_1", "type": "Preflight", "response": {"url": reply_url, "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "preflight_1"}},
            {"method": "Network.responseReceived", "params": {"requestId": "xhr_1", "type": "XHR", "response": {"url": reply_url, "status": 200}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "xhr_1"}},
        ]
        fake_cdp.call.return_value = {
            "body": json.dumps({"status_code": 0, "has_more": 0, "comments": [{"cid": "7000000000000009402", "reply_id": "7000000000000009401", "text": "楼中楼回复", "user": {"nickname": "回复者"}}]}),
            "base64Encoded": False,
        }
        net.collect(fake_cdp)
        # Preflight requestId must NEVER be fetched via Network.getResponseBody
        fake_cdp.call.assert_called_once_with("Network.getResponseBody", {"requestId": "xhr_1"}, timeout=4.0)
        self.assertEqual(len(net.comment_replies), 1)

        # Offscreen button triggers a post-scroll re-locate before clicking settled coordinates
        net2 = dread.NetworkCapture()
        cdp2 = mock.MagicMock()
        cdp2.events = []
        locs = [
            {"found": True, "label": "展开1条回复", "was_offscreen": True, "x": 1040.0, "y": 420.0},
            {"found": True, "label": "展开1条回复", "was_offscreen": False, "x": 1046.0, "y": 558.0},
        ]
        def fake_click(x, y):
            net2.comment_replies.append({"status_code": 0, "has_more": 0, "comments": [{"cid": "7000000000000009402"}]})
            net2.comment_reply_meta.append({"item_id": "7000000000000000940", "comment_id": "7000000000000009401"})
        cdp2.click_point.side_effect = fake_click
        with mock.patch.object(dread, "_locate_expand_reply_button", side_effect=locs) as m_loc, \
             mock.patch.object(dread.time, "sleep", return_value=None):
            info = dread._find_and_click_expand_reply_buttons(
                cdp2,
                net2,
                budget=dread.ReadBudget(timeout_s=15.0, heartbeat_s=0.0),
                target_comments=[{"cid": "7000000000000009401", "author": "测试者", "text": "@测试", "reply_count": 1}],
                max_threads=5,
            )
        self.assertEqual(m_loc.call_count, 2)
        cdp2.click_point.assert_called_once_with(1046.0, 558.0)
        self.assertEqual(info["clicked"], 1)

    def test_comments_cli_cid_flag_and_notification_jump_fallback(self):
        """Regression: `comments --cid <cid>` falls back to notification jump when buried in huge hot post."""
        p = argparse.ArgumentParser()
        sub = p.add_subparsers(dest="cmd", required=True)
        dread.register_read_subparsers(sub)
        ns = p.parse_args(["comments", "7000000000000000950", "--cid", "7000000000000000951", "--limit", "20"])
        self.assertEqual(ns.cid, "7000000000000000951")

        aid = "7000000000000000950"
        target_cid = "7000000000000000951"
        note_url = f"https://www.douyin.com/note/{aid}"
        modal_url = f"https://www.douyin.com/user/self?modal_id={aid}"
        budget = dread.ReadBudget(timeout_s=25.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()
        # Hot post has 789 total comments; initial page has 1 unrelated hot comment
        net.comment_lists.append({
            "status_code": 0, "total": 789, "cursor": 10, "has_more": 1,
            "comments": [{"cid": "7000000000000000101", "aweme_id": aid, "text": "热门评论1", "reply_comment_total": 0, "user": {"nickname": "路人甲"}}],
        })
        net.comment_list_meta.append({"aweme_id": aid, "cursor": "0"})

        def fake_jump(cdp, net_arg, *, aweme_id, target_cid="", author_hint="", budget=None):
            net_arg.comment_lists.clear()
            net_arg.comment_list_meta.clear()
            net_arg.comment_lists.append({
                "status_code": 0, "total": 789, "cursor": 10, "has_more": 1,
                "comments": [
                    {"cid": target_cid, "aweme_id": aweme_id, "text": "@测试接收者", "reply_comment_total": 0, "user": {"nickname": "测试艾特好友"}},
                    {"cid": "7000000000000000101", "aweme_id": aweme_id, "text": "热门评论1", "reply_comment_total": 0, "user": {"nickname": "路人甲"}},
                ],
            })
            net_arg.comment_list_meta.append({"aweme_id": aweme_id, "cursor": "0"})
            return {"jumped": True, "url": modal_url, "page_type": "modal", "category": "at"}

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasArticleDom" in expr:
                return {"url": note_url, "ready_state": "complete", "has_note_detail": True}
            if "hasCaptchaText" in expr:
                return {"url": note_url, "title": "热门图文 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "visibleLoginModal": False, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if expr == "location.href":
                return note_url
            if "found_visible_list" in expr:
                return {"found_visible_list": True, "total_dom_items": 2, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return True

        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call_js_fn.side_effect = lambda fn, args=None, **kw: fake_eval(fn, **kw)
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        import douyin_browse as _dbrowse
        args = argparse.Namespace(target=aid, limit=20, cid=target_cid, with_replies=False, max_reply_threads=5, replies_of="", sort="hot", keep_page=False)
        with mock.patch.object(dread, "_open_note_comments_tab", return_value={"clicked": True, "label": "评论(789)"}), \
             mock.patch.object(dread, "_scroll_visible_comment_list", return_value={"ok": True, "moved": True, "reached_edge": False}), \
             mock.patch.object(_dbrowse, "jump_to_comment_via_notification", side_effect=fake_jump) as m_jump, \
             mock.patch.object(dread.time, "sleep", return_value=None):
            res, code = dread._read_comments_on_page(fake_cdp, net, args, note_url, aid, budget, t0=1000.0)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        m_jump.assert_called_once()
        self.assertEqual(res["comments"][0]["cid"], target_cid)
        self.assertEqual(res["comments"][0]["author"], "测试艾特好友")
        self.assertTrue(res["meta"]["notification_jump"]["jumped"])

    def test_comments_cli_insert_ids_and_pin_cid_o1_pinning(self):
        """Regression (Issue #1): `comments <aweme_id> --insert-ids <cid>` pins comment at index 0 in O(1)."""
        p = argparse.ArgumentParser()
        sub = p.add_subparsers(dest="cmd", required=True)
        dread.register_read_subparsers(sub)
        ns1 = p.parse_args(["comments", "7000000000000000960", "--insert-ids", "7000000000000000961"])
        self.assertEqual(ns1.insert_ids, "7000000000000000961")
        ns2 = p.parse_args(["comments", "7000000000000000960", "--pin-cid", "7000000000000000962"])
        self.assertEqual(ns2.pin_cid_opt, "7000000000000000962")

        aid = "7000000000000000960"
        target_cid = "7000000000000000961"
        vid_url = f"https://www.douyin.com/video/{aid}"
        budget = dread.ReadBudget(timeout_s=25.0, heartbeat_s=0.0)
        fake_cdp = mock.MagicMock()
        fake_cdp.events = []
        net = dread.NetworkCapture()
        net.comment_lists.append({
            "status_code": 0, "total": 9876, "cursor": 20, "has_more": 1,
            "comments": [{"cid": "7000000000000000101", "aweme_id": aid, "text": "前排高赞热评", "reply_comment_total": 0, "user": {"nickname": "路人甲"}}],
        })
        net.comment_list_meta.append({"url": f"https://www.douyin.com/aweme/v1/web/comment/list/?aweme_id={aid}&cursor=0&count=20", "aweme_id": aid, "cursor": "0"})

        def fake_call_fn(fn_decl, args=None, **kw):
            a = args or {}
            if a.get("action") == "verify_comment_by_insert_ids":
                return {
                    "ok": True,
                    "http_status": 200,
                    "status_code": 0,
                    "total": 9876,
                    "matched": True,
                    "matched_index": 0,
                    "pinned_comment": {
                        "cid": target_cid,
                        "aweme_id": aid,
                        "text": "我的沉底评论秒级定位",
                        "create_time": 1735001234,
                        "digg_count": 0,
                        "reply_comment_total": 0,
                        "ip_label": "北京",
                        "user": {"nickname": "示例账号", "sec_uid": "MS4wLjAB_self", "uid": "10088"},
                        "reply_comment": [],
                    },
                }
            if "hasArticleDom" in fn_decl:
                return {"url": vid_url, "ready_state": "complete", "has_video_ready": True}
            if "found_visible_list" in fn_decl:
                return {"found_visible_list": True, "total_dom_items": 1, "empty_hint": False, "restricted_text": "", "panel_text": "", "items": []}
            return True

        def fake_eval(expr, await_promise=False, timeout=15.0):
            if "hasCaptchaText" in expr:
                return {"url": vid_url, "title": "热门视频 - 抖音", "hasCaptchaText": False, "visibleCaptchaBoxes": 0, "visibleLoginModal": False, "loginBlocking": False, "unavailable": False}
            if "autoplay_exists" in expr:
                return {"play_data_state": "pause", "has_pause_cls": True, "media": [], "autoplay_exists": False}
            if expr == "location.href":
                return vid_url
            return fake_call_fn(expr)

        fake_cdp.call_js_fn.side_effect = fake_call_fn
        fake_cdp.eval_js.side_effect = fake_eval
        fake_cdp.call.return_value = {"cookies": [{"name": "sessionid"}]}

        import douyin_browse as _dbrowse
        args = argparse.Namespace(
            target=aid, limit=20, cid="", insert_ids=target_cid, pin_cid_opt="",
            with_replies=False, max_reply_threads=5, replies_of="", sort="hot", keep_page=False,
        )
        with mock.patch.object(dread, "_scroll_visible_comment_list", side_effect=AssertionError("Must not scroll for --insert-ids O(1) lookup")), \
             mock.patch.object(_dbrowse, "jump_to_comment_via_notification", side_effect=AssertionError("Must not open notification drawer for --insert-ids")), \
             mock.patch.object(dread.time, "sleep", return_value=None):
            res, code = dread._read_comments_on_page(fake_cdp, net, args, vid_url, aid, budget, t0=1000.0)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["insert_ids_verified"])
        self.assertEqual(res["pinned_cid"], target_cid)
        self.assertEqual(res["meta"]["scroll_rounds"], 0)
        self.assertTrue(res["meta"]["insert_ids"]["pinned"])
        self.assertEqual(res["comments"][0]["cid"], target_cid)
        self.assertEqual(res["comments"][0]["text"], "我的沉底评论秒级定位")
        self.assertEqual(res["comments"][1]["cid"], "7000000000000000101")


if __name__ == "__main__":
    unittest.main()
