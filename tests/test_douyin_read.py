#!/opt/seestars/venv/bin/python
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


if __name__ == "__main__":
    unittest.main()
