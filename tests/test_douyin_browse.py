#!/opt/seestars/venv/bin/python
"""Offline unit tests for douyin_browse.py (feed/profile/search/notifications/follow/engage)."""
import argparse
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import douyin_actions as da
import douyin_browse as dbrowse
import douyin_cdp as cdpmod


class TestDouyinBrowsePure(unittest.TestCase):
    def test_normalize_profile_url(self):
        self.assertEqual(dbrowse.normalize_profile_url("self"), "https://www.douyin.com/user/self")
        self.assertEqual(dbrowse.normalize_profile_url("MS4wLjAB_abc"), "https://www.douyin.com/user/MS4wLjAB_abc")
        self.assertEqual(dbrowse.normalize_profile_url("/user/self"), "https://www.douyin.com/user/self")
        with self.assertRaises(ValueError):
            dbrowse.normalize_profile_url("https://www.douyin.com/chat")

    def test_normalize_follow_target(self):
        url, uid = dbrowse.normalize_follow_target("MS4wLjABAAAA_test_creator_01")
        self.assertEqual(url, "https://www.douyin.com/user/MS4wLjABAAAA_test_creator_01")
        self.assertEqual(uid, "MS4wLjABAAAA_test_creator_01")

        url2, uid2 = dbrowse.normalize_follow_target(
            "https://www.douyin.com/user/MS4wLjABAAAA_test_creator_02?from_tab_name=main"
        )
        self.assertEqual(url2, "https://www.douyin.com/user/MS4wLjABAAAA_test_creator_02")
        self.assertEqual(uid2, "MS4wLjABAAAA_test_creator_02")

        url3, uid3 = dbrowse.normalize_follow_target("/user/MS4wLjABAAAA_test_creator_03")
        self.assertEqual(url3, "https://www.douyin.com/user/MS4wLjABAAAA_test_creator_03")
        self.assertEqual(uid3, "MS4wLjABAAAA_test_creator_03")

        for bad in (
            "", "self", "/user/self", "https://www.douyin.com/user/self",
            "https://www.douyin.com/chat", "https://example.com/user/abc123456",
            "https://www.douyin.com/video/7000000000000000001", "short",
        ):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                dbrowse.normalize_follow_target(bad)

    def test_extract_works_from_post_and_search_payloads_enriched(self):
        post_pl = [{
            "aweme_list": [
                {
                    "aweme_id": "7000000000000000001",
                    "aweme_type": 0,
                    "desc": "示例博主B测试视频",
                    "is_top": True,
                    "user_digged": 1,
                    "collect_stat": 0,
                    "author": {
                        "nickname": "测试作者",
                        "sec_uid": "MS4wLjABAAAA_author_01",
                        "unique_id": "creator_demo_01",
                    },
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
        self.assertEqual(works[0]["author_sec_uid"], "MS4wLjABAAAA_author_01")
        self.assertEqual(works[0]["author_unique_id"], "creator_demo_01")
        self.assertTrue(works[0]["is_top"])
        self.assertTrue(works[0]["is_liked"])
        self.assertFalse(works[0]["is_collected"])
        self.assertEqual(works[1]["type"], "note")
        self.assertEqual(works[1]["author_sec_uid"], "")
        self.assertEqual(works[1]["author_unique_id"], "")
        self.assertEqual(works[1]["url"], "https://www.douyin.com/note/7000000000000000002")

        search_pl = [{"data": [{"aweme_info": post_pl[0]["aweme_list"][0]}]}]
        sworks = dbrowse.extract_works_from_search_payloads(search_pl, limit=5)
        self.assertEqual(len(sworks), 1)
        self.assertEqual(sworks[0]["aweme_id"], "7000000000000000001")
        self.assertEqual(sworks[0]["author_sec_uid"], "MS4wLjABAAAA_author_01")
        self.assertEqual(sworks[0]["author_unique_id"], "creator_demo_01")

    def test_user_search_xhr_parsing_and_exact_match(self):
        payloads = [{
            "status_code": 0,
            "user_list": [
                {
                    "user_info": {
                        "nickname": "DemoCreatorAlpha",
                        "sec_uid": "MS4wLjABAAAA_user_001",
                        "unique_id": "Alpha_ID_88",
                        "short_id": "10088001",
                        "uid": "100000001",
                        "follower_count": 12500,
                        "total_favorited": 98765,
                        "secret": 0,
                        "signature": "分享编程与摄影",
                        "custom_verify": "优质科技创作者",
                        "follow_status": 1,
                        "follower_status": 1,
                    }
                },
                {
                    "user_info": {
                        "nickname": "DemoCreatorAlpha高仿号",
                        "sec_uid": "MS4wLjABAAAA_user_002",
                        "unique_id": "fake_alpha_99",
                        "short_id": "10088002",
                        "uid": "100000002",
                        "follower_count": 42,
                        "total_favorited": 100,
                        "secret": 1,
                        "signature": "",
                        "custom_verify": "",
                        "follow_status": 0,
                        "follower_status": 0,
                    }
                },
            ],
        }]

        # 1. Exact match by unique_id (case-insensitive) + total_favorited & is_private (Item 7)
        u_by_uid = dbrowse.extract_users_from_search_payloads(payloads, query="alpha_id_88", limit=10)
        self.assertEqual(len(u_by_uid), 2)
        self.assertTrue(u_by_uid[0]["exact_match"])
        self.assertEqual(u_by_uid[0]["exact_match_field"], "unique_id")
        self.assertEqual(u_by_uid[0]["total_favorited"], 98765)
        self.assertFalse(u_by_uid[0]["is_private"])
        self.assertEqual(u_by_uid[0]["follow_status"], 2)
        self.assertEqual(u_by_uid[0]["follow_label"], "互相关注")
        self.assertEqual(u_by_uid[0]["verified"], "优质科技创作者")
        self.assertEqual(u_by_uid[0]["profile_url"], "https://www.douyin.com/user/MS4wLjABAAAA_user_001")
        self.assertFalse(u_by_uid[1]["exact_match"])
        self.assertIsNone(u_by_uid[1]["exact_match_field"])
        self.assertEqual(u_by_uid[1]["total_favorited"], 100)
        self.assertTrue(u_by_uid[1]["is_private"])
        self.assertEqual(u_by_uid[1]["follow_status"], 0)

        # 2. Exact match by short_id
        u_by_sid = dbrowse.extract_users_from_search_payloads(payloads, query="10088002", limit=10)
        self.assertFalse(u_by_sid[0]["exact_match"])
        self.assertTrue(u_by_sid[1]["exact_match"])
        self.assertEqual(u_by_sid[1]["exact_match_field"], "short_id")

        # 3. Exact match by nickname (case-insensitive)
        u_by_nick = dbrowse.extract_users_from_search_payloads(payloads, query="democreatoralpha", limit=10)
        self.assertTrue(u_by_nick[0]["exact_match"])
        self.assertEqual(u_by_nick[0]["exact_match_field"], "nickname")
        self.assertFalse(u_by_nick[1]["exact_match"])

        # 4. Embedded user card inside general search data[]
        gen_payloads = [{
            "data": [
                {
                    "type": 4,
                    "user_list": [{
                        "user_info": {
                            "nickname": "嵌入式博主",
                            "sec_uid": "MS4wLjABAAAA_embed_01",
                            "unique_id": "embed_01",
                            "short_id": "20001",
                            "uid": "200001",
                            "follower_count": 999,
                            "follow_status": 1,
                            "follower_status": 0,
                        }
                    }],
                }
            ]
        }]
        matched = dbrowse.extract_users_from_search_payloads(gen_payloads, query="embed_01", limit=5)
        self.assertEqual(len(matched), 1)
        self.assertTrue(matched[0]["exact_match"])
        self.assertEqual(matched[0]["exact_match_field"], "unique_id")
        self.assertEqual(matched[0]["follow_status"], 1)
        self.assertEqual(matched[0]["follow_label"], "已关注")

    def test_rich_profile_parsing_and_private_tab_detection(self):
        prof_pl = [{
            "status_code": 0,
            "user": {
                "nickname": "创作者样例",
                "sec_uid": "MS4wLjABAAAA_prof_01",
                "unique_id": "sample_uid_01",
                "signature": "记录日常与技术",
                "ip_location": "IP属地：上海",
                "follower_count": 3200,
                "following_count": 128,
                "total_favorited": 45600,
                "aweme_count": 64,
                "follow_status": 1,
                "follower_status": 0,
                "show_favorite_list": False,
            },
        }]
        prof = dbrowse.parse_profile_detail(prof_pl, dom_profile={"nickname": "DOM回退名"}, is_self=False)
        self.assertEqual(prof["nickname"], "创作者样例")
        self.assertEqual(prof["sec_uid"], "MS4wLjABAAAA_prof_01")
        self.assertEqual(prof["unique_id"], "sample_uid_01")
        self.assertEqual(prof["ip_location"], "IP属地：上海")
        self.assertEqual(prof["follower_count"], 3200)
        self.assertEqual(prof["following_count"], 128)
        self.assertEqual(prof["total_favorited"], 45600)
        self.assertEqual(prof["aweme_count"], 64)
        self.assertEqual(prof["follow_status"], 1)
        self.assertEqual(prof["follow_label"], "已关注")

        # Self profile with public/private work counts (Item 8: aweme_count=5, top tab "作品 2" -> public=2, private=3)
        prof_self = dbrowse.parse_profile_detail(
            [{"user": {"nickname": "我的测试主页", "sec_uid": "MS4wLjAB_self", "aweme_count": 5}}],
            dom_profile={"nickname": "我的测试主页", "unique_id": "my_id", "public_aweme_count": 2},
            is_self=True,
        )
        self.assertEqual(prof_self["nickname"], "我的测试主页")
        self.assertEqual(prof_self["aweme_count"], 5)
        self.assertEqual(prof_self["public_aweme_count"], 2)
        self.assertEqual(prof_self["private_aweme_count"], 3)
        self.assertIsNone(prof_self["follow_status"])
        self.assertEqual(prof_self["follow_label"], "自己")
        self.assertEqual(dbrowse.compute_profile_work_counts(5, None), (None, None))
        self.assertEqual(dbrowse.compute_profile_work_counts(2, 5), (5, 0))

        # Private likes via profile show_favorite_list=False
        is_priv, msg = dbrowse.detect_private_tab("likes", [], profile_xhr_user=prof_pl[0]["user"])
        self.assertTrue(is_priv)
        self.assertIn("隐藏", msg)

        # Private likes via XHR status_code != 0
        is_priv2, msg2 = dbrowse.detect_private_tab("likes", [{"status_code": 2150, "status_msg": "喜欢列表仅自己可见"}])
        self.assertTrue(is_priv2)
        self.assertIn("仅自己可见", msg2)

        # Private favorites via DOM notice
        is_priv3, msg3 = dbrowse.detect_private_tab("favorites", [], dom_notice="由于该用户隐私设置，收藏内容不可见")
        self.assertTrue(is_priv3)
        self.assertIn("不可见", msg3)

        # Private likes via profile favorite_permission == 1 or tab lock icon (other user)
        is_priv_perm, _ = dbrowse.detect_private_tab("likes", [], profile_xhr_user={"favorite_permission": 1}, is_self=False)
        self.assertTrue(is_priv_perm)
        is_priv_lock, _ = dbrowse.detect_private_tab("likes", [], has_lock_icon=True, is_self=False)
        self.assertTrue(is_priv_lock)

        # Own profile (/user/self): lock icon + show_favorite_list=False MUST NOT be treated as private!
        is_self_priv, _ = dbrowse.detect_private_tab(
            "likes",
            [],
            profile_xhr_user={"show_favorite_list": False, "favorite_permission": 1},
            has_lock_icon=True,
            is_self=True,
        )
        self.assertFalse(is_self_priv)

        # Article type (aweme_type=163) parsed cleanly
        art = dbrowse.parse_aweme_item_dict({
            "aweme_id": "7000000000000000099",
            "aweme_type": 163,
            "desc": "长图文示例标题",
            "author": {"nickname": "专栏作者", "sec_uid": "MS4wLjAB_art_1", "unique_id": "art_uid"},
            "statistics": {"digg_count": 120},
        })
        self.assertEqual(art["type"], "article")
        self.assertEqual(art["url"], "https://www.douyin.com/article/7000000000000000099")

        # Public posts never marked private
        is_priv4, _ = dbrowse.detect_private_tab("posts", [], dom_notice="私密")
        self.assertFalse(is_priv4)

    def test_notifications_xhr_parsing_and_filtering(self):
        payloads = [{
            "status_code": 0,
            "total_unread": 3,
            "notice_list_v2": [
                {
                    "nid_str": "n_like_1",
                    "type": 41,
                    "create_time": 1700000100,
                    "has_read": False,
                    "digg": {
                        "from_user": [{"nickname": "粉丝甲", "sec_uid": "MS4wLjAB_f1", "unique_id": "fan_01"}],
                        "aweme": {"aweme_id": "7000000000000000001", "aweme_type": 0},
                        "content": "赞了你的作品",
                    },
                },
                {
                    "nid_str": "n_comment_1",
                    "type": 31,
                    "create_time": 1700000200,
                    "has_read": False,
                    "comment": {
                        "from_user": {"nickname": "粉丝乙", "sec_uid": "MS4wLjAB_f2", "unique_id": "fan_02"},
                        "comment": {"cid": "7000000000000000111", "text": "拍得太好了！", "aweme_id": "7000000000000000002"},
                        "aweme": {"aweme_id": "7000000000000000002", "aweme_type": 68, "images": [{"uri": "x"}]},
                    },
                },
                {
                    "nid_str": "n_at_1",
                    "type": 45,
                    "create_time": 1700000300,
                    "has_read": True,
                    "at": {
                        "from_user": {"nickname": "粉丝丙", "sec_uid": "MS4wLjAB_f3", "unique_id": "fan_03"},
                        "content": "@你 一起来看",
                        "aweme": {"aweme_id": "7000000000000000003", "aweme_type": 0},
                        "cid": "7000000000000000222",
                    },
                },
                {
                    "nid_str": "n_follow_1",
                    "type": 33,
                    "create_time": 1700000400,
                    "has_read": False,
                    "follow": {
                        "from_user": {"nickname": "粉丝丁", "sec_uid": "MS4wLjAB_f4", "unique_id": "fan_04"},
                        "content": "关注了你",
                    },
                },
                # Duplicate notice_id should be deduped
                {
                    "nid_str": "n_follow_1",
                    "type": 33,
                    "create_time": 1700000400,
                    "has_read": False,
                    "follow": {
                        "from_user": {"nickname": "粉丝丁", "sec_uid": "MS4wLjAB_f4", "unique_id": "fan_04"},
                        "content": "关注了你",
                    },
                },
                # type=9009 interactive_notice (recommend)
                {
                    "nid_str": "n_rec_1",
                    "type": 9009,
                    "create_time": 1700000500,
                    "has_read": True,
                    "interactive_notice": {
                        "from_user": [{"nickname": "粉丝戊", "sec_uid": "MS4wLjAB_f5", "unique_id": "fan_05"}],
                        "aweme": {"aweme_id": "7000000000000000004", "aweme_type": 0},
                        "content": "",
                        "title": {"title": "推荐了你的作品"},
                    },
                },
            ],
        }]

        res_all = dbrowse.extract_notifications_from_payloads(payloads, category="all", limit=20)
        self.assertEqual(res_all["unread_count"], 3)
        self.assertEqual(len(res_all["items"]), 5)
        self.assertEqual(res_all["items"][-1]["type"], "other")
        self.assertEqual(res_all["items"][-1]["content"], "推荐了你的作品")

        res_comment = dbrowse.extract_notifications_from_payloads(payloads, category="comment", limit=20)
        self.assertEqual(len(res_comment["items"]), 1)
        c_item = res_comment["items"][0]
        self.assertEqual(c_item["type"], "comment")
        self.assertEqual(c_item["from_user"]["nickname"], "粉丝乙")
        self.assertEqual(c_item["cid"], "7000000000000000111")
        self.assertEqual(c_item["work_url"], "https://www.douyin.com/note/7000000000000000002")
        self.assertEqual(c_item["content"], "拍得太好了！")
        self.assertTrue(c_item["is_unread"])

        res_at_unread = dbrowse.extract_notifications_from_payloads(payloads, category="at", limit=20, unread_only=True)
        self.assertEqual(len(res_at_unread["items"]), 0)

        res_unread = dbrowse.extract_notifications_from_payloads(payloads, category="all", limit=2, unread_only=True)
        self.assertEqual(len(res_unread["items"]), 2)
        self.assertTrue(all(x["is_unread"] for x in res_unread["items"]))

    def test_notifications_subtypes_relation_and_online_status(self):
        """Item 6 regression: distinguish comment_work vs reply_comment, like_work vs like_comment, relation & online tags."""
        payloads = [{
            "status_code": 0,
            "notice_list_v2": [
                {
                    "nid_str": "n_c_work",
                    "type": 31,
                    "create_time": 1700010001,
                    "has_read": False,
                    "comment": {
                        "comment_type": 1,
                        "label_text": "",
                        "comment": {
                            "cid": "7000000000000000301",
                            "text": "这个视频很有启发",
                            "reply_id": "0",
                            "user": {"nickname": "测试读者A", "sec_uid": "MS4wLjAB_r1", "follow_status": 0},
                        },
                        "aweme": {"aweme_id": "7000000000000000011", "aweme_type": 0},
                    },
                },
                {
                    "nid_str": "n_c_reply",
                    "type": 31,
                    "create_time": 1700010002,
                    "has_read": False,
                    "comment": {
                        "comment_type": 2,
                        "label_text": "朋友",
                        "parent_id": "7000000000000000300",
                        "comment": {
                            "cid": "7000000000000000302",
                            "text": "同意你的看法",
                            "reply_id": "0",
                            "user": {"nickname": "好友用户B", "sec_uid": "MS4wLjAB_r2", "follow_status": 2, "follower_status": 1},
                        },
                        "reply_comment": {"cid": "7000000000000000300", "text": "我的原评论内容"},
                        "aweme": {"aweme_id": "7000000000000000011", "aweme_type": 0},
                    },
                },
                {
                    "nid_str": "n_l_work",
                    "type": 41,
                    "create_time": 1700010003,
                    "has_read": True,
                    "digg": {
                        "digg_type": 1,
                        "from_user": [{"nickname": "测试读者C", "sec_uid": "MS4wLjAB_r3", "follow_status": 0}],
                        "aweme": {"aweme_id": "7000000000000000012", "aweme_type": 0},
                    },
                },
                {
                    "nid_str": "n_l_comment",
                    "type": 41,
                    "create_time": 1700010004,
                    "has_read": False,
                    "digg": {
                        "digg_type": 3,
                        "real_cid": "7000000000000000401",
                        "comment": {"cid": "7000000000000000401", "text": "被点赞的评论文本"},
                        "from_user": [{"nickname": "互关用户D", "sec_uid": "MS4wLjAB_r4", "follow_status": 2, "follower_status": 1}],
                        "aweme": {"aweme_id": "7000000000000000012", "aweme_type": 0},
                    },
                },
            ],
        }]

        res = dbrowse.extract_notifications_from_payloads(payloads, category="all", limit=10)
        items = {it["notice_id"]: it for it in res["items"]}

        # comment_work
        self.assertEqual(items["n_c_work"]["subtype"], "comment_work")
        self.assertEqual(items["n_c_work"]["action_label"], "评论了你的作品")
        self.assertEqual(items["n_c_work"]["replied_comment_text"], "")
        self.assertEqual(items["n_c_work"]["parent_cid"], "")

        # reply_comment + label_text="朋友"
        self.assertEqual(items["n_c_reply"]["subtype"], "reply_comment")
        self.assertEqual(items["n_c_reply"]["action_label"], "回复了你的评论")
        self.assertEqual(items["n_c_reply"]["replied_comment_text"], "我的原评论内容")
        self.assertEqual(items["n_c_reply"]["parent_cid"], "7000000000000000300")
        self.assertEqual(items["n_c_reply"]["relation_label"], "朋友")

        # like_work
        self.assertEqual(items["n_l_work"]["subtype"], "like_work")
        self.assertEqual(items["n_l_work"]["action_label"], "赞了你的作品")
        self.assertEqual(items["n_l_work"]["target_cid"], "")

        # like_comment + mutual fallback relation_label
        self.assertEqual(items["n_l_comment"]["subtype"], "like_comment")
        self.assertEqual(items["n_l_comment"]["action_label"], "赞了你的评论")
        self.assertEqual(items["n_l_comment"]["target_cid"], "7000000000000000401")
        self.assertEqual(items["n_l_comment"]["cid"], "7000000000000000401")
        self.assertEqual(items["n_l_comment"]["liked_comment_text"], "被点赞的评论文本")
        self.assertEqual(items["n_l_comment"]["relation_label"], "互相关注")

        # DOM online status enrichment
        dbrowse.enrich_notifications_with_online_status(res["items"], {"好友用户B": "1小时前在线"})
        self.assertEqual(items["n_c_reply"]["online_status"], "1小时前在线")
        self.assertEqual(items["n_c_work"]["online_status"], "")

    def test_parse_feed_item_snapshot_fiber_primary_and_advance_settle(self):
        """Item 3 regression: React Fiber memoizedProps.item populates exact stats/state even when DOM action bar is lazy/empty."""
        raw_fiber = {
            "found": True,
            "url": "https://www.douyin.com/?recommend=1",
            "aweme_id": "7000000000000000081",
            "has_live_el": False,
            "live_hint_text": "",
            "author": "",
            "title": "",
            "digg_state": "",
            "digg_count": "",
            "collect_state": "",
            "collect_count": "",
            "comment_count": "",
            "fiber": {
                "aweme_id": "7000000000000000081",
                "aweme_type": 0,
                "title": "推荐流示例视频",
                "author": "推荐流作者",
                "author_sec_uid": "MS4wLjAB_feed_1",
                "follow_status": 0,
                "follower_status": 0,
                "digg_count": 131000,
                "comment_count": 3328,
                "collect_count": 11000,
                "share_count": 25000,
                "user_digged": 0,
                "user_collected": 1,
            },
        }
        parsed = dbrowse.parse_feed_item_snapshot(raw_fiber)
        self.assertTrue(parsed["found"])
        self.assertEqual(parsed["source"], "fiber")
        self.assertEqual(parsed["author"], "推荐流作者")
        self.assertEqual(parsed["author_sec_uid"], "MS4wLjAB_feed_1")
        self.assertEqual(parsed["digg_count"], 131000)
        self.assertEqual(parsed["comment_count"], 3328)
        self.assertEqual(parsed["collect_count"], 11000)
        self.assertEqual(parsed["share_count"], 25000)
        self.assertFalse(parsed["is_liked"])
        self.assertTrue(parsed["is_collected"])

        # Fallback to DOM when fiber is absent
        raw_dom = {
            "found": True,
            "url": "https://www.douyin.com/?recommend=1",
            "fiber": None,
            "aweme_id": "7000000000000000082",
            "has_live_el": False,
            "live_hint_text": "",
            "author": "DOM回退作者",
            "title": "DOM标题",
            "digg_state": "video-player-is-digged",
            "digg_count": "1.2万",
            "collect_state": "video-player-no-collect",
            "collect_count": "500",
            "comment_count": "98",
        }
        parsed_dom = dbrowse.parse_feed_item_snapshot(raw_dom)
        self.assertEqual(parsed_dom["source"], "dom")
        self.assertTrue(parsed_dom["is_liked"])
        self.assertFalse(parsed_dom["is_collected"])
        self.assertEqual(parsed_dom["digg_count"], "1.2万")

        # _advance_one_feed_item(--prev): waits briefly when slide flips vid before author/counts hydrate
        fake_cdp = _FakeCDPClient("https://www.douyin.com/?recommend=1")
        fake_cdp.dispatch_key = lambda key, **kw: None
        seq = iter([
            {"found": True, "aweme_id": "7000000000000000082", "author": "后一条作者", "title": "T2", "is_live": False, "digg_count": 200, "comment_count": 10},
            {"found": True, "aweme_id": "7000000000000000081", "author": "", "title": "", "is_live": False, "digg_count": "", "comment_count": ""},
            {"found": True, "aweme_id": "7000000000000000081", "author": "上一条作者", "title": "T1", "is_live": False, "digg_count": 131000, "comment_count": 3328},
        ])
        with mock.patch.object(dbrowse, "read_active_feed_item", side_effect=lambda _c: next(seq)), \
             mock.patch.object(dbrowse.time, "sleep", return_value=None):
            moved, method, item = dbrowse._advance_one_feed_item(fake_cdp, direction="prev")
        self.assertTrue(moved)
        self.assertEqual(method, "key_ArrowUp")
        self.assertEqual(item["aweme_id"], "7000000000000000081")
        self.assertEqual(item["author"], "上一条作者")
        self.assertEqual(item["digg_count"], 131000)

    def test_follow_state_evaluation_and_outcome_classification(self):
        # Consistent not_following
        st1 = dbrowse.evaluate_follow_state(
            {"found": True, "text": "关注"},
            profile_xhr={"follow_status": 0, "follower_status": 0},
        )
        self.assertEqual(st1["state"], "not_following")
        self.assertTrue(st1["reliable"])
        self.assertFalse(dbrowse.is_follow_state_satisfied(st1["state"], unfollow=False))
        self.assertTrue(dbrowse.is_follow_state_satisfied(st1["state"], unfollow=True))

        # Consistent mutual
        st2 = dbrowse.evaluate_follow_state(
            {"found": True, "text": "互相关注"},
            profile_xhr={"follow_status": 1, "follower_status": 1},
        )
        self.assertEqual(st2["state"], "mutual")
        self.assertTrue(dbrowse.is_follow_state_satisfied(st2["state"], unfollow=False))
        self.assertFalse(dbrowse.is_follow_state_satisfied(st2["state"], unfollow=True))

        # DOM vs XHR conflict -> unclear (MUST refuse blind toggle!)
        st_conflict = dbrowse.evaluate_follow_state(
            {"found": True, "text": "已关注"},
            profile_xhr={"follow_status": 0, "follower_status": 0},
        )
        self.assertEqual(st_conflict["state"], "unclear")
        self.assertFalse(st_conflict["reliable"])
        self.assertIsNone(dbrowse.is_follow_state_satisfied(st_conflict["state"], unfollow=False))

        # Outcome: dual verified follow (exercises real cdpmod.translate_douyin_error)
        ok_out = dbrowse.classify_follow_outcome(
            action_type="follow",
            unfollow=False,
            submit_res={"http_status": 200, "status_code": 0, "status_msg": "", "follow_status": 1},
            submit_failures=[],
            state_after={"state": "following"},
        )
        self.assertTrue(ok_out["ok"])
        self.assertEqual(ok_out["ledger_status"], da.STATUS_CONFIRMED)
        self.assertTrue(ok_out["dual_verified"])
        self.assertEqual(ok_out["exit_code"], cdpmod.EXIT_OK)

        # Outcome: explicit backend rejection with real cdpmod.translate_douyin_error
        rej_out = dbrowse.classify_follow_outcome(
            action_type="follow",
            unfollow=False,
            submit_res={"http_status": 200, "status_code": 2053, "status_msg": "privacy_blocked"},
            submit_failures=[],
            state_after={"state": "not_following"},
            toast_text="由于对方隐私设置，无法关注",
        )
        self.assertFalse(rej_out["ok"])
        self.assertEqual(rej_out["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(rej_out["exit_code"], cdpmod.EXIT_FAILED_DEFINITE)
        self.assertEqual(rej_out["error_code"], 2053)
        self.assertEqual(rej_out["error_category"], "blocked_by_user")
        self.assertIn("隐私", rej_out["human_message"])
        self.assertFalse(rej_out["retryable"])
        self.assertEqual(rej_out["toast_text"], "由于对方隐私设置，无法关注")

        # Outcome: auth error -> pause_for_human + EXIT_CAPTCHA_OR_AUTH
        auth_out = dbrowse.classify_follow_outcome(
            action_type="follow",
            unfollow=False,
            submit_res={"http_status": 200, "status_code": 8, "status_msg": "未登录"},
            submit_failures=[],
            state_after={"state": "not_following"},
        )
        self.assertFalse(auth_out["ok"])
        self.assertTrue(auth_out["pause_for_human"])
        self.assertEqual(auth_out["error_category"], "auth_required")
        self.assertEqual(auth_out["exit_code"], cdpmod.EXIT_CAPTCHA_OR_AUTH)

        # Outcome: ambiguous (no XHR & no DOM flip) -> UNKNOWN_NEED_AUDIT
        amb_out = dbrowse.classify_follow_outcome(
            action_type="follow",
            unfollow=False,
            submit_res=None,
            submit_failures=[],
            state_after={"state": "not_following"},
        )
        self.assertFalse(amb_out["ok"])
        self.assertEqual(amb_out["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(amb_out["exit_code"], cdpmod.EXIT_UNKNOWN_AUDIT)

    def test_is_feed_item_live(self):
        self.assertTrue(dbrowse.is_feed_item_live({"has_live_el": True, "live_hint_text": ""}))
        self.assertTrue(dbrowse.is_feed_item_live({"has_live_el": False, "live_hint_text": "CCTV6 点击进入直播间"}))
        self.assertFalse(dbrowse.is_feed_item_live({"has_live_el": False, "live_hint_text": "正常短视频标题"}))

    def test_parse_chunked_search_stream_and_anchored_notice_regex(self):
        # 1. Hex-length-framed chunked JSON from /aweme/v1/web/general/search/stream/
        chunked_raw = (
            '12a\r\n'
            '{"status_code":0,"data":[{"aweme_info":{"aweme_id":"7000000000000000051","aweme_type":0,'
            '"desc":"流式搜索测试","author":{"nickname":"流式作者","sec_uid":"MS4wLjAB_s1","unique_id":"stream_u1"},'
            '"statistics":{"digg_count":99}}}]}\r\n'
            '8f\r\n'
            '{"status_code":0,"data":[{"user_list":[{"user_info":{"nickname":"流式用户","sec_uid":"MS4wLjAB_s2",'
            '"unique_id":"stream_u2","follow_status":0}}]}]}\r\n'
            '0\r\n\r\n'
        )
        parsed = dbrowse.parse_json_or_chunked_stream(chunked_raw)
        self.assertEqual(len(parsed), 2)
        works = dbrowse.extract_works_from_search_payloads(parsed, limit=5)
        self.assertEqual(len(works), 1)
        self.assertEqual(works[0]["author_sec_uid"], "MS4wLjAB_s1")
        self.assertEqual(works[0]["author_unique_id"], "stream_u1")
        users = dbrowse.extract_users_from_search_payloads(parsed, query="stream_u2", limit=5)
        self.assertEqual(len(users), 1)
        self.assertTrue(users[0]["exact_match"])

        # 2. Anchored NOTIFICATIONS_URL_RE rejects sub-endpoints like /notice/count/
        self.assertIsNotNone(dbrowse.NOTIFICATIONS_URL_RE.search(
            "https://www.douyin.com/aweme/v1/web/notice/?notice_group=960&count=10&is_mark_read=1"
        ))
        self.assertIsNone(dbrowse.NOTIFICATIONS_URL_RE.search(
            "https://www.douyin.com/aweme/v1/web/notice/count/?source=web"
        ))
        self.assertIsNone(dbrowse.NOTIFICATIONS_URL_RE.search(
            "https://www.douyin.com/aweme/v1/web/notice/unread/"
        ))
        self.assertFalse(dbrowse._has_notice_list_payload([{"status_code": 0, "count": 5}]))
        self.assertTrue(dbrowse._has_notice_list_payload([{"status_code": 0, "notice_list_v2": []}]))

    def test_network_capture_batch_drain_leaves_events_empty(self):
        fake = _FakeCDPClient("https://www.douyin.com/")
        fake.events = [
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "r1",
                    "response": {"url": "https://www.douyin.com/aweme/v1/web/aweme/post/?sec_user_id=x", "status": 200},
                },
            },
            {"method": "Network.loadingFinished", "params": {"requestId": "r1"}},
        ]
        lc = dbrowse.ListNetworkCapture(dbrowse.POST_LIST_URL_RE)
        lc.drain(fake)
        self.assertEqual(fake.events, [])
        self.assertIn("r1", lc.finished)

        fake.events = [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "r2",
                    "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/commit/follow/user/?a=1"},
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "r2",
                    "response": {"url": "https://www.douyin.com/aweme/v1/web/commit/follow/user/?a=1", "status": 200},
                },
            },
            {"method": "Network.loadingFinished", "params": {"requestId": "r2"}},
        ]
        mc = dbrowse.MultiNetworkCapture({"submit": dbrowse.FOLLOW_COMMIT_URL_RE}, submit_keys={"submit"})
        mc.drain(fake)
        self.assertEqual(fake.events, [])
        self.assertEqual(len(mc.submit_requests), 1)
        self.assertIn("r2", mc.finished)


class _FakeCDPClient:
    def __init__(self, url: str, target_id: str = "T_WORK"):
        self.url = url
        self.target_id = target_id
        self.events = []
        self.clicks = []
        self.calls = []
        self.closed = False

    def call(self, method, params=None, timeout=15.0):
        self.calls.append((method, params))
        if method == "Page.navigate" and params and params.get("url"):
            self.url = params["url"]
        return {}

    def bring_to_front(self):
        pass

    def pause_media(self):
        return 0

    def pump_events(self, duration=0.25):
        pass

    def eval_js(self, expr, await_promise=False, timeout=15.0):
        if expr.strip() == "location.href":
            return self.url
        return None

    def human_click(self, x, y, **kwargs):
        self.clicks.append((x, y))

    def close(self):
        self.closed = True


class TestDouyinBrowseWorkflows(unittest.TestCase):
    def _make_follow_args(self, **overrides):
        base = {
            "target": "MS4wLjABAAAA_target_01",
            "unfollow": False,
            "task_id": "task_follow_01",
            "send": False,
            "dry_run": False,
            "audit_retry": False,
            "max_attempts": 2,
            "no_park": False,
            "reuse_if_loaded": False,
            "no_lock": True,
        }
        base.update(overrides)
        return argparse.Namespace(**base)

    def test_run_search_user_and_general_workflows(self):
        # 1. User search returns structured users with exact_match
        fake_cdp = _FakeCDPClient("https://www.douyin.com/search/creator_demo?type=user")

        class _FakeUserSearchNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["user_search"]:
                    self.payloads["user_search"].append({
                        "status_code": 0,
                        "user_list": [
                            {
                                "user_info": {
                                    "nickname": "示范达人",
                                    "sec_uid": "MS4wLjABAAAA_demo_1",
                                    "unique_id": "Creator_Demo",
                                    "short_id": "88001",
                                    "uid": "90001",
                                    "follower_count": 5000,
                                    "signature": "测试签名",
                                    "custom_verify": "认证达人",
                                    "follow_status": 0,
                                }
                            }
                        ],
                    })

        ns_user = argparse.Namespace(keyword="creator_demo", search_type="user", limit=5, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeUserSearchNet):
            res, code = dbrowse.run_search(ns_user)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["search_type"], "user")
        self.assertEqual(res["source"], "xhr")
        self.assertEqual(res["exact_match_count"], 1)
        self.assertEqual(res["users"][0]["index"], 1)
        self.assertTrue(res["users"][0]["exact_match"])
        self.assertEqual(res["users"][0]["exact_match_field"], "unique_id")
        self.assertIn(("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS), fake_cdp.calls)
        mock_park.assert_called_once()

        # 2. General search returns enriched works AND matched_users
        fake_cdp2 = _FakeCDPClient("https://www.douyin.com/search/python?type=general")

        class _FakeGenSearchNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["search"]:
                    self.payloads["search"].append({
                        "status_code": 0,
                        "data": [
                            {
                                "user_list": [{
                                    "user_info": {
                                        "nickname": "Python讲师",
                                        "sec_uid": "MS4wLjABAAAA_py_1",
                                        "unique_id": "python",
                                        "short_id": "12345",
                                        "uid": "12345",
                                        "follower_count": 2000,
                                        "follow_status": 0,
                                    }
                                }],
                            },
                            {
                                "aweme_info": {
                                    "aweme_id": "7000000000000000010",
                                    "aweme_type": 0,
                                    "desc": "Python技巧合集",
                                    "author": {
                                        "nickname": "Python讲师",
                                        "sec_uid": "MS4wLjABAAAA_py_1",
                                        "unique_id": "python",
                                    },
                                    "statistics": {"digg_count": 321},
                                }
                            },
                        ],
                    })

        ns_gen = argparse.Namespace(keyword="python", search_type="general", limit=5, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp2), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp2.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeGenSearchNet):
            res2, code2 = dbrowse.run_search(ns_gen)

        self.assertEqual(code2, cdpmod.EXIT_OK)
        self.assertEqual(res2["count"], 1)
        self.assertEqual(res2["works"][0]["author_sec_uid"], "MS4wLjABAAAA_py_1")
        self.assertEqual(res2["works"][0]["author_unique_id"], "python")
        self.assertEqual(len(res2["matched_users"]), 1)
        self.assertTrue(res2["matched_users"][0]["exact_match"])

    def test_run_profile_rich_and_private_likes_tab(self):
        prof_url = "https://www.douyin.com/user/MS4wLjABAAAA_priv_01"
        fake_cdp = _FakeCDPClient(prof_url)

        class _FakeProfileNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                # Deliberately inject /user/profile/self/ alongside /user/profile/other/ to prove
                # other-user profile NEVER gets polluted by self profile or follow_label="自己"!
                if not self.payloads["profile_self"]:
                    self.payloads["profile_self"].append({
                        "status_code": 0,
                        "user": {
                            "nickname": "错误自身账号",
                            "sec_uid": "MS4wLjABAAAA_self_99",
                            "unique_id": "self_id_99",
                            "aweme_count": 5,
                        },
                    })
                    self.raw_records["profile_self"].append({
                        "url": "https://www.douyin.com/aweme/v1/web/user/profile/self/",
                        "http_status": 200,
                        "payload": self.payloads["profile_self"][0],
                    })
                if not self.payloads["profile_other"]:
                    self.payloads["profile_other"].append({
                        "status_code": 0,
                        "user": {
                            "nickname": "隐私测试博主",
                            "sec_uid": "MS4wLjABAAAA_priv_01",
                            "unique_id": "priv_demo_01",
                            "signature": "简介文本",
                            "ip_location": "IP属地：北京",
                            "follower_count": 888,
                            "following_count": 20,
                            "total_favorited": 9999,
                            "aweme_count": 12,
                            "follow_status": 0,
                            "show_favorite_list": False,
                        },
                    })
                if not self.payloads["posts"]:
                    self.payloads["posts"].append({"status_code": 0, "aweme_list": []})

        ns = argparse.Namespace(target="MS4wLjABAAAA_priv_01", tab="likes", limit=10, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeProfileNet), \
             mock.patch.object(dbrowse, "_read_profile_dom_info", return_value={"nickname": "隐私测试博主", "url": prof_url}), \
             mock.patch.object(dbrowse, "_click_profile_tab", return_value={"found": True, "text": "喜欢"}), \
             mock.patch.object(dbrowse, "_read_profile_tab_dom_works", return_value={"items": [], "notice_text": "该用户喜欢列表不可见", "url": prof_url}):
            res, code = dbrowse.run_profile(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["profile_name"], "隐私测试博主")
        self.assertEqual(res["profile"]["sec_uid"], "MS4wLjABAAAA_priv_01")
        self.assertEqual(res["profile"]["follow_label"], "未关注")
        self.assertNotEqual(res["profile"]["follow_label"], "自己")
        self.assertEqual(res["profile"]["ip_location"], "IP属地：北京")
        self.assertEqual(res["profile"]["follower_count"], 888)
        self.assertEqual(res["tab"], "likes")
        self.assertTrue(res["tab_private"])
        self.assertTrue(len(res["tab_message"]) > 0)
        self.assertEqual(res["works"], [])
        self.assertEqual(res["count"], 0)
        mock_park.assert_called_once()

        # Verify extract_raw_profile_user strictly refuses mismatched sec_uid
        mismatched = dbrowse.extract_raw_profile_user(
            [{"user": {"nickname": "他人", "sec_uid": "MS4wLjAB_other"}}],
            expected_sec_uid="MS4wLjAB_expected",
        )
        self.assertIsNone(mismatched)

    def test_run_profile_other_posts_waits_for_delayed_post_xhr(self):
        """Bug 4a regression: do NOT break early on user-info + profile_other while aweme/post XHR arrives later."""
        prof_url = "https://www.douyin.com/user/MS4wLjABAAAA_delayed_01"
        fake_cdp = _FakeCDPClient(prof_url)
        collect_ticks = [0]

        class _DelayedPostsNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                collect_ticks[0] += 1
                # Tick 1: profile_other arrives first, posts XHR has NOT arrived yet
                if not self.payloads["profile_other"]:
                    self.payloads["profile_other"].append({
                        "status_code": 0,
                        "user": {
                            "nickname": "延迟加载博主",
                            "sec_uid": "MS4wLjABAAAA_delayed_01",
                            "unique_id": "delayed_u1",
                            "aweme_count": 19,
                            "follow_status": 1,
                            "secret": 0,
                        },
                    })
                # Tick 3: aweme/post XHR arrives later (~6.4s on Pi)
                if collect_ticks[0] >= 3 and not self.payloads["posts"]:
                    self.payloads["posts"].append({
                        "status_code": 0,
                        "has_more": 1,
                        "aweme_list": [
                            {"aweme_id": "7000000000000000071", "aweme_type": 0, "desc": "延迟作品1", "author": {"nickname": "延迟加载博主"}},
                            {"aweme_id": "7000000000000000072", "aweme_type": 0, "desc": "延迟作品2", "author": {"nickname": "延迟加载博主"}},
                        ],
                    })

        # During ticks 1-2, user-info is visible in DOM while user-post-list has 0 links yet
        fake_cdp.eval_js = lambda expr, **kw: (
            prof_url if expr.strip() == "location.href" else {
                "has_info_dom": True,
                "has_posts_dom": False,
                "has_empty_or_private_dom": False,
            }
        )

        ns = argparse.Namespace(target="MS4wLjABAAAA_delayed_01", tab="posts", limit=2, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _DelayedPostsNet), \
             mock.patch.object(dbrowse, "_read_profile_dom_info", return_value={"nickname": "延迟加载博主", "url": prof_url}), \
             mock.patch.object(dbrowse, "_read_profile_tab_dom_works", return_value={"items": [], "notice_text": "", "url": prof_url}):
            res, code = dbrowse.run_profile(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "xhr")
        self.assertEqual(res["profile_name"], "延迟加载博主")
        self.assertEqual(res["profile"]["follow_label"], "已关注")
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["aweme_count"], 19)
        self.assertTrue(res["has_more"])
        self.assertGreaterEqual(collect_ticks[0], 3)
        # Compact /aweme/post/ author lacks unique_id -> backfilled from profile.unique_id on tab="posts"
        self.assertEqual(res["works"][0]["author_unique_id"], "delayed_u1")
        self.assertEqual(res["works"][1]["author_unique_id"], "delayed_u1")

    def test_run_profile_self_likes_ignores_owner_lock_icon(self):
        prof_url = "https://www.douyin.com/user/self"
        fake_cdp = _FakeCDPClient(prof_url)

        class _FakeSelfLikesNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["profile_self"]:
                    self.payloads["profile_self"].append({
                        "status_code": 0,
                        "user": {
                            "nickname": "本人测试号",
                            "sec_uid": "MS4wLjAB_self_1",
                            "show_favorite_list": False,
                            "favorite_permission": 1,
                        },
                    })
                if not self.payloads["posts"]:
                    self.payloads["posts"].append({"status_code": 0, "aweme_list": []})
                if not self.payloads["likes"]:
                    self.payloads["likes"].append({
                        "status_code": 0,
                        "has_more": 0,
                        "aweme_list": [
                            {"aweme_id": "7000000000000000061", "aweme_type": 0, "desc": "自己喜欢的视频", "author": {"nickname": "创作者X"}},
                        ],
                    })

        ns = argparse.Namespace(target="self", tab="likes", limit=5, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeSelfLikesNet), \
             mock.patch.object(dbrowse, "_read_profile_dom_info", return_value={"nickname": "本人测试号", "url": prof_url}), \
             mock.patch.object(dbrowse, "_click_profile_tab", return_value={"found": True, "has_lock_icon": True, "text": "喜欢"}), \
             mock.patch.object(dbrowse, "_read_profile_tab_dom_works", return_value={"items": [], "notice_text": "", "url": prof_url}):
            res, code = dbrowse.run_profile(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["tab"], "likes")
        self.assertFalse(res["tab_private"])
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["works"][0]["aweme_id"], "7000000000000000061")
        # tab="likes" MUST NOT backfill profile.unique_id onto other creators' works
        self.assertEqual(res["works"][0]["author_unique_id"], "")

    def test_run_profile_favorites_tab_with_inertial_scroll(self):
        prof_url = "https://www.douyin.com/user/self"
        fake_cdp = _FakeCDPClient(prof_url)
        scroll_calls = []

        class _FakeFavNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["profile_self"]:
                    self.payloads["profile_self"].append({
                        "status_code": 0,
                        "user": {"nickname": "测试本人", "sec_uid": "MS4wLjAB_self", "aweme_count": 5},
                    })
                if not self.payloads["posts"]:
                    self.payloads["posts"].append({"status_code": 0, "aweme_list": []})
                if len(scroll_calls) == 0 and not self.payloads["favorites"]:
                    self.payloads["favorites"].append({
                        "status_code": 0,
                        "has_more": 1,
                        "aweme_list": [
                            {"aweme_id": "7000000000000000021", "aweme_type": 0, "desc": "收藏1", "author": {"nickname": "作者1"}},
                        ],
                    })
                elif len(scroll_calls) >= 1 and len(self.payloads["favorites"]) < 2:
                    self.payloads["favorites"].append({
                        "status_code": 0,
                        "has_more": 0,
                        "aweme_list": [
                            {"aweme_id": "7000000000000000022", "aweme_type": 0, "desc": "收藏2", "author": {"nickname": "作者2"}},
                        ],
                    })

        def fake_scroll(cdp, delta_y=680, **kw):
            scroll_calls.append(delta_y)
            return {"ok": True, "moved": True, "reached_edge": False}

        ns = argparse.Namespace(target="self", tab="favorites", limit=2, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse.cdpmod, "human_scroll", side_effect=fake_scroll), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeFavNet), \
             mock.patch.object(dbrowse, "_read_profile_dom_info", return_value={"nickname": "测试本人", "url": prof_url}), \
             mock.patch.object(dbrowse, "_click_profile_tab", return_value={"found": True, "has_lock_icon": False, "text": "收藏"}), \
             mock.patch.object(dbrowse, "_read_profile_tab_dom_works", return_value={"items": [], "notice_text": "", "url": prof_url}):
            res, code = dbrowse.run_profile(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertEqual(res["tab"], "favorites")
        self.assertFalse(res["tab_private"])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["aweme_count"], 5)
        self.assertFalse(res["has_more"])
        self.assertEqual([w["aweme_id"] for w in res["works"]], ["7000000000000000021", "7000000000000000022"])
        self.assertEqual(len(scroll_calls), 1)

    def test_run_search_retries_transient_login_expired_without_pausing(self):
        fake_cdp = _FakeCDPClient("https://www.douyin.com/search/python?type=user")

        class _FakeUserSearchNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["user_search"]:
                    self.payloads["user_search"].append({
                        "status_code": 0,
                        "user_list": [{"user_info": {"nickname": "Python示例", "sec_uid": "MS4wLjAB_py_99", "unique_id": "python"}}],
                    })

        safety_seq = [
            {"captcha_detected": False, "login_expired": True, "unavailable": False, "url": fake_cdp.url},
            {"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url},
        ]
        ns = argparse.Namespace(keyword="python", search_type="user", limit=5, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", side_effect=safety_seq), \
             mock.patch.object(dbrowse.cdpmod, "log_safety_pause") as mock_pause, \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeUserSearchNet):
            res, code = dbrowse.run_search(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 1)
        mock_pause.assert_not_called()

    def test_run_notifications_panel_not_opened_fails_with_exit_4(self):
        fake_cdp = _FakeCDPClient("https://www.douyin.com/user/self")

        class _EmptyNotifNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                pass

        ns = argparse.Namespace(category="all", limit=10, unread_only=False, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _EmptyNotifNet), \
             mock.patch.object(dbrowse, "_trigger_notifications_panel", return_value={"found": True, "panel_opened": False, "attempts": 2}), \
             mock.patch.object(dbrowse.time, "sleep", return_value=None):
            fake_cdp.eval_js = lambda expr, **kw: True
            # Speed up empty XHR wait loop
            orig_time = dbrowse.time.time
            ticks = [0.0]
            def fast_time():
                ticks[0] += 3.5
                return ticks[0]
            with mock.patch.object(dbrowse.time, "time", side_effect=fast_time):
                res, code = dbrowse.run_notifications(ns)

        self.assertEqual(code, cdpmod.EXIT_FAILED_DEFINITE)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "notifications_panel_not_opened")
        self.assertEqual(res["source"], "none")
        mock_park.assert_called_once()

    def test_run_notifications_workflow_work_tab_only(self):
        fake_cdp = _FakeCDPClient("https://www.douyin.com/user/self")

        class _FakeNotifNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["notice"]:
                    self.payloads["notice"].append({
                        "status_code": 0,
                        "total_unread": 2,
                        "notice_list_v2": [
                            {
                                "nid_str": "nid_101",
                                "type": 31,
                                "create_time": 1700001000,
                                "has_read": False,
                                "comment": {
                                    "from_user": {"nickname": "互动用户A", "sec_uid": "MS4wLjAB_a1", "unique_id": "u_a1"},
                                    "comment": {"cid": "7000000000000000501", "text": "写得真清晰", "aweme_id": "7000000000000000005"},
                                    "aweme": {"aweme_id": "7000000000000000005", "aweme_type": 0},
                                },
                            },
                            {
                                "nid_str": "nid_102",
                                "type": 41,
                                "create_time": 1700001100,
                                "has_read": True,
                                "digg": {
                                    "from_user": [{"nickname": "互动用户B", "sec_uid": "MS4wLjAB_b1", "unique_id": "u_b1"}],
                                    "aweme": {"aweme_id": "7000000000000000005", "aweme_type": 0},
                                    "content": "赞了你的作品",
                                },
                            },
                        ],
                    })

        ns = argparse.Namespace(category="comment", limit=20, unread_only=True, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeNotifNet), \
             mock.patch.object(dbrowse, "_trigger_notifications_panel", return_value={"found": True, "x": 1120.0, "y": 32.0}):
            # Header hydration check returns True immediately
            fake_cdp.eval_js = lambda expr, **kw: True
            res, code = dbrowse.run_notifications(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["unread_count"], 2)
        self.assertEqual(res["category"], "comment")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["items"][0]["notice_id"], "nid_101")
        self.assertEqual(res["items"][0]["cid"], "7000000000000000501")
        self.assertTrue(res["items"][0]["is_unread"])
        mock_park.assert_called_once()

    def test_run_follow_gates_already_dryrun_send_unfollow_and_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            send_env = Path(td) / "send.env"
            send_env.write_text("SEESTARS_ALLOW_SEND=0\n", encoding="utf-8")

            # 1. --send without --task-id -> EXIT_INVALID_ARG
            res, code = dbrowse.run_follow(
                self._make_follow_args(send=True, task_id=""),
                db_path=db_path,
                send_env_file=send_env,
            )
            self.assertEqual(code, cdpmod.EXIT_INVALID_ARG)
            self.assertEqual(res["error"], "missing_--task-id_required_for_--send")

            # 2. --send with send.env closed -> EXIT_BLOCKED_GATE
            res, code = dbrowse.run_follow(
                self._make_follow_args(send=True, task_id="t1"),
                db_path=db_path,
                send_env_file=send_env,
            )
            self.assertEqual(code, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res["error"], "blocked_by_send_env")

            # Open send.env for live workflow mocks
            send_env.write_text("SEESTARS_ALLOW_SEND=1\n", encoding="utf-8")
            sec_uid = "MS4wLjABAAAA_target_01"
            prof_url = f"https://www.douyin.com/user/{sec_uid}"

            # 3. Already following -> ZERO clicks, status="already", ledger marked CONFIRMED!
            fake_cdp = _FakeCDPClient(prof_url)
            with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
                 mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
                 mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
                 mock.patch.object(dbrowse, "_locate_follow_button_dom", return_value={"found": True, "text": "已关注", "source": "e2e", "rect": {"x": 100, "y": 200, "width": 80, "height": 36}}):
                res, code = dbrowse.run_follow(
                    self._make_follow_args(send=True, task_id="t_already"),
                    db_path=db_path,
                    send_env_file=send_env,
                )
            self.assertEqual(code, cdpmod.EXIT_OK)
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "already")
            self.assertFalse(res["clicked"])
            self.assertEqual(fake_cdp.clicks, [])
            row = da.get_action("t_already", sec_uid, "follow", db_path=db_path)
            self.assertEqual(row["status"], da.STATUS_CONFIRMED)
            self.assertEqual(row["attempt_count"], 0)

            # 3B. --unfollow when already not_following -> ZERO clicks, status="already"
            fake_cdp_u = _FakeCDPClient(prof_url)
            with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp_u), \
                 mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
                 mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
                 mock.patch.object(dbrowse, "_locate_follow_button_dom", return_value={"found": True, "text": "关注", "source": "e2e", "rect": {"x": 100, "y": 200, "width": 80, "height": 36}}):
                res_u, code_u = dbrowse.run_follow(
                    self._make_follow_args(unfollow=True, send=True, task_id="t_unfollow_already"),
                    db_path=db_path,
                    send_env_file=send_env,
                )
            self.assertEqual(code_u, cdpmod.EXIT_OK)
            self.assertEqual(res_u["action"], "unfollow")
            self.assertEqual(res_u["status"], "already")
            self.assertEqual(fake_cdp_u.clicks, [])

            # 4. Dry-run when not_following -> ZERO clicks, zero ledger writes, status="would_click"
            fake_cdp2 = _FakeCDPClient(prof_url)
            with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp2), \
                 mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
                 mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
                 mock.patch.object(dbrowse, "_locate_follow_button_dom", return_value={"found": True, "text": "关注", "source": "e2e", "rect": {"x": 100, "y": 200, "width": 80, "height": 36}}), \
                 mock.patch.object(dbrowse, "_prepare_follow_button_with_occlusion", return_value={"found": True, "source": "e2e", "click_point": {"x": 140.0, "y": 218.0}, "occlusion": {"ok": True}}):
                res, code = dbrowse.run_follow(
                    self._make_follow_args(send=False, dry_run=True, task_id="t_dry"),
                    db_path=db_path,
                    send_env_file=send_env,
                )
            self.assertEqual(code, cdpmod.EXIT_OK)
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["status"], "would_click")
            self.assertEqual(fake_cdp2.clicks, [])
            self.assertIsNone(da.get_action("t_dry", sec_uid, "follow", db_path=db_path))

            # 5. Real --send -> single click + XHR confirmed + DOM flip -> CONFIRMED
            fake_cdp3 = _FakeCDPClient(prof_url)
            btn_states = [
                {"found": True, "text": "关注"},
                {"found": True, "text": "关注"},
                {"found": True, "text": "关注"},
                {"found": True, "text": "已关注"},
                {"found": True, "text": "已关注"},
            ]
            btn_iter = iter(btn_states)
            def next_btn(_cdp):
                return next(btn_iter, {"found": True, "text": "已关注"})

            class _FakeNetOk(dbrowse.MultiNetworkCapture):
                def collect(self, cdp, include_unfinished_submit=False):
                    if fake_cdp3.clicks and not self.raw_records["submit"]:
                        self.raw_records["submit"].append({
                            "url": "https://www.douyin.com/aweme/v1/web/commit/follow/user/",
                            "http_status": 200,
                            "payload": {"status_code": 0, "follow_status": 1},
                        })

            with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp3), \
                 mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
                 mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
                 mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0), \
                 mock.patch.object(dbrowse.cdpmod, "capture_visible_toast", return_value=""), \
                 mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeNetOk), \
                 mock.patch.object(dbrowse, "_locate_follow_button_dom", side_effect=next_btn), \
                 mock.patch.object(dbrowse, "_prepare_follow_button_with_occlusion", return_value={"found": True, "source": "e2e", "click_point": {"x": 140.0, "y": 218.0}, "occlusion": {"ok": True}}):
                res, code = dbrowse.run_follow(
                    self._make_follow_args(send=True, task_id="t_send_ok"),
                    db_path=db_path,
                    send_env_file=send_env,
                )
            self.assertEqual(code, cdpmod.EXIT_OK)
            self.assertTrue(res["ok"])
            self.assertTrue(res["dual_verified"])
            self.assertEqual(len(fake_cdp3.clicks), 1)
            row_ok = da.get_action("t_send_ok", sec_uid, "follow", db_path=db_path)
            self.assertEqual(row_ok["status"], da.STATUS_CONFIRMED)

            # 6. Real --send -> backend rejection surfaces real cdpmod human_message + toast -> FAILED_DEFINITE
            fake_cdp4 = _FakeCDPClient(prof_url)

            class _FakeNetRej(dbrowse.MultiNetworkCapture):
                def collect(self, cdp, include_unfinished_submit=False):
                    if fake_cdp4.clicks and not self.raw_records["submit"]:
                        self.raw_records["submit"].append({
                            "url": "https://www.douyin.com/aweme/v1/web/commit/follow/user/",
                            "http_status": 200,
                            "payload": {"status_code": 2053, "status_msg": "blocked_by_privacy"},
                        })

            with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp4), \
                 mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
                 mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
                 mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0), \
                 mock.patch.object(dbrowse.cdpmod, "capture_visible_toast", return_value="由于对方隐私设置，当前无法关注"), \
                 mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeNetRej), \
                 mock.patch.object(dbrowse, "_locate_follow_button_dom", return_value={"found": True, "text": "关注"}), \
                 mock.patch.object(dbrowse, "_prepare_follow_button_with_occlusion", return_value={"found": True, "source": "e2e", "click_point": {"x": 140.0, "y": 218.0}, "occlusion": {"ok": True}}):
                res, code = dbrowse.run_follow(
                    self._make_follow_args(send=True, task_id="t_send_rej"),
                    db_path=db_path,
                    send_env_file=send_env,
                )
            self.assertEqual(code, cdpmod.EXIT_FAILED_DEFINITE)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], 2053)
            self.assertEqual(res["error_category"], "blocked_by_user")
            self.assertIn("隐私", res["human_message"])
            self.assertFalse(res["retryable"])
            self.assertEqual(res["toast_text"], "由于对方隐私设置，当前无法关注")
            row_rej = da.get_action("t_send_rej", sec_uid, "follow", db_path=db_path)
            self.assertEqual(row_rej["status"], da.STATUS_FAILED_DEFINITE)

            # 7. Ledger UNKNOWN_NEED_AUDIT blocks re-send unless --audit-retry
            da.mark("t_audit_blk", sec_uid, "follow", da.STATUS_UNKNOWN_NEED_AUDIT, detail="prev_unknown", db_path=db_path)
            res_blk, code_blk = dbrowse.run_follow(
                self._make_follow_args(send=True, task_id="t_audit_blk", audit_retry=False),
                db_path=db_path,
                send_env_file=send_env,
            )
            self.assertEqual(code_blk, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res_blk["error"], "blocked_by_ledger_state")

    def test_engage_single_load_captcha_abort_and_error_transparency(self):
        # 1. Clean single-load combo (like -> favorite -> comment)
        react_calls = []
        comment_calls = []
        def fake_react(act, ns):
            react_calls.append((act, ns.reuse_if_loaded, ns.no_park))
            return {"ok": True, "status": "would_click", "page_type": "article"}, 0
        def fake_comment(ns):
            comment_calls.append((ns.reuse_if_loaded, ns.no_park))
            return {"ok": True, "dry_run": True, "page_type": "article"}, 0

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
        self.assertEqual(res["page_type"], "article")
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["human_message"], "")
        self.assertEqual(react_calls, [("like", False, True), ("favorite", True, True)])
        self.assertEqual(comment_calls, [(True, False)])

        # 2. Sub-step failure surfaces human_message, error_category, error_code, retryable
        def fake_comment_denied(ns):
            return {
                "ok": False,
                "error": "comment_rejected",
                "error_code": 3002123,
                "error_category": "permission_denied",
                "human_message": "作者限制评论（仅好友/部分用户可评或该作品已限制评论）",
                "retryable": False,
                "toast_text": "由于作者隐私设置，无法评论",
            }, cdpmod.EXIT_FAILED_DEFINITE

        with mock.patch.object(dbrowse.dr, "run_react", side_effect=fake_react), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=fake_comment_denied), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res_err, code_err = dbrowse.run_engage(args)
        self.assertEqual(code_err, cdpmod.EXIT_FAILED_DEFINITE)
        self.assertFalse(res_err["ok"])
        self.assertEqual(res_err["error_code"], 3002123)
        self.assertEqual(res_err["error_category"], "permission_denied")
        self.assertIn("作者限制评论", res_err["human_message"])
        self.assertFalse(res_err["retryable"])
        self.assertEqual(len(res_err["errors"]), 1)
        self.assertEqual(res_err["errors"][0]["step"], "comment")

        # 3. Captcha on step 1 MUST abort steps 2 & 3 immediately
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

    def test_cli_subparser_registration(self):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd", required=True)
        dbrowse.register_browse_subparsers(sub)

        # search --type user and --search-type user both map to search_type
        ns1 = parser.parse_args(["search", "demo_kw", "--type", "user", "--limit", "5"])
        self.assertEqual(ns1.search_type, "user")
        self.assertEqual(ns1.limit, 5)
        ns2 = parser.parse_args(["search", "demo_kw", "--search-type", "video"])
        self.assertEqual(ns2.search_type, "video")

        # profile --tab
        ns3 = parser.parse_args(["profile", "self", "--tab", "likes", "--limit", "12"])
        self.assertEqual(ns3.tab, "likes")
        self.assertEqual(ns3.limit, 12)
        ns4 = parser.parse_args(["profile", "--tab", "favorites"])
        self.assertEqual(ns4.target, "self")
        self.assertEqual(ns4.tab, "favorites")

        # notifications
        ns5 = parser.parse_args(["notifications", "--category", "comment", "--limit", "15", "--unread-only"])
        self.assertEqual(ns5.category, "comment")
        self.assertEqual(ns5.limit, 15)
        self.assertTrue(ns5.unread_only)

        # follow
        ns6 = parser.parse_args(["follow", "MS4wLjABAAAA_test", "--unfollow", "--send", "--task-id", "t99", "--reuse-if-loaded"])
        self.assertEqual(ns6.target, "MS4wLjABAAAA_test")
        self.assertTrue(ns6.unfollow)
        self.assertTrue(ns6.send)
        self.assertEqual(ns6.task_id, "t99")
        self.assertTrue(ns6.reuse_if_loaded)

        # follow --send and --dry-run mutually exclusive
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["follow", "MS4wLjABAAAA_test", "--send", "--dry-run"])

        # engage --type article accepted
        ns7 = parser.parse_args(["engage", "7000000000000000001", "--type", "article", "--like"])
        self.assertEqual(ns7.type, "article")
        self.assertTrue(ns7.like)

    def test_profile_location_fields_and_self_ip_location_fallback(self):
        # 1. /user/profile/self/ omits ip_location but provides province/city/district/location
        prof_self = dbrowse.parse_profile_detail(
            [{
                "status_code": 0,
                "user": {
                    "nickname": "自测账号A",
                    "sec_uid": "MS4wLjAB_self_loc1",
                    "location": "北京",
                    "province": "北京",
                    "city": "北京",
                    "district": "海淀",
                },
            }],
            is_self=True,
        )
        self.assertEqual(prof_self["ip_location"], "北京·海淀")
        self.assertEqual(prof_self["location"], "北京")
        self.assertEqual(prof_self["province"], "北京")
        self.assertEqual(prof_self["city"], "北京")
        self.assertEqual(prof_self["district"], "海淀")

        # 2. Duplicate province/city without district -> never "北京·北京"
        prof_dedup = dbrowse.parse_profile_detail(
            [{
                "status_code": 0,
                "user": {
                    "nickname": "自测账号B",
                    "sec_uid": "MS4wLjAB_self_loc2",
                    "province": "北京",
                    "city": "北京",
                    "district": "",
                    "location": "",
                },
            }],
            is_self=True,
        )
        self.assertEqual(prof_dedup["ip_location"], "北京")

        # 3. Province with "市" suffix deduplicates against city ("北京市" + "北京" + "朝阳区")
        prof_suffix = dbrowse.parse_profile_detail(
            [{
                "status_code": 0,
                "user": {
                    "nickname": "自测账号C",
                    "sec_uid": "MS4wLjAB_self_loc3",
                    "province": "北京市",
                    "city": "北京",
                    "district": "朝阳区",
                },
            }],
            is_self=True,
        )
        self.assertEqual(prof_suffix["ip_location"], "北京市·朝阳区")

        # 4. location-only fallback ("上海·浦东")
        prof_loc_only = dbrowse.parse_profile_detail(
            [{
                "status_code": 0,
                "user": {
                    "nickname": "自测账号D",
                    "sec_uid": "MS4wLjAB_self_loc4",
                    "location": "上海·浦东",
                },
            }],
            is_self=True,
        )
        self.assertEqual(prof_loc_only["ip_location"], "上海·浦东")

        # 5. Explicit XHR ip_location on /user/profile/other/ is NEVER overwritten by fallback
        prof_other = dbrowse.parse_profile_detail(
            [{
                "status_code": 0,
                "user": {
                    "nickname": "他人账号E",
                    "sec_uid": "MS4wLjAB_other_loc5",
                    "ip_location": "IP属地：广东",
                    "province": "北京",
                    "city": "北京",
                    "district": "海淀",
                },
            }],
            is_self=False,
        )
        self.assertEqual(prof_other["ip_location"], "IP属地：广东")
        self.assertEqual(prof_other["city"], "北京")
        self.assertEqual(prof_other["district"], "海淀")

        # 6. DOM ip_location fallback preserved when XHR ip_location is absent
        prof_dom_ip = dbrowse.parse_profile_detail(
            [{"status_code": 0, "user": {"nickname": "他人账号F", "sec_uid": "MS4wLjAB_other_loc6"}}],
            dom_profile={"ip_location": "深圳 南山"},
            is_self=False,
        )
        self.assertEqual(prof_dom_ip["ip_location"], "深圳 南山")

    def test_backfill_profile_works_author_unique_id(self):
        profile = {"sec_uid": "MS4wLjAB_owner_1", "unique_id": "owner_uid_1"}
        works = [
            {"aweme_id": "7000000000000000101", "author_sec_uid": "MS4wLjAB_owner_1", "author_unique_id": ""},
            {"aweme_id": "7000000000000000102", "author_sec_uid": "", "author_unique_id": ""},
            {"aweme_id": "7000000000000000103", "author_sec_uid": "MS4wLjAB_coauthor_2", "author_unique_id": ""},
            {"aweme_id": "7000000000000000104", "author_sec_uid": "MS4wLjAB_owner_1", "author_unique_id": "existing_uid"},
        ]
        # likes/favorites tabs MUST NOT backfill
        likes_copy = [dict(w) for w in works]
        dbrowse.backfill_profile_works_author_unique_id(likes_copy, profile, tab="likes")
        self.assertEqual(likes_copy[0]["author_unique_id"], "")
        self.assertEqual(likes_copy[1]["author_unique_id"], "")

        fav_copy = [dict(w) for w in works]
        dbrowse.backfill_profile_works_author_unique_id(fav_copy, profile, tab="favorites")
        self.assertEqual(fav_copy[0]["author_unique_id"], "")

        # posts tab backfills matching/empty sec_uid, leaves co-author and existing unique_id untouched
        posts_copy = [dict(w) for w in works]
        dbrowse.backfill_profile_works_author_unique_id(posts_copy, profile, tab="posts")
        self.assertEqual(posts_copy[0]["author_unique_id"], "owner_uid_1")
        self.assertEqual(posts_copy[1]["author_unique_id"], "owner_uid_1")
        self.assertEqual(posts_copy[2]["author_unique_id"], "")
        self.assertEqual(posts_copy[3]["author_unique_id"], "existing_uid")

    def test_notifications_online_status_hydration_and_nickname_cleanup(self):
        # 1. Pure nickname cleaning & enrichment (strips badges/newlines without mutilating real names like '老朋友')
        self.assertEqual(dbrowse.clean_notification_dom_nickname("示例用户A\n朋友\n1小时前在线"), "示例用户A")
        self.assertEqual(dbrowse.clean_notification_dom_nickname("示例用户B 朋友"), "示例用户B")
        self.assertEqual(dbrowse.clean_notification_dom_nickname("老朋友"), "老朋友")

        items = [
            {"notice_id": "n1", "online_status": "", "from_user": {"nickname": "示例用户A"}},
            {"notice_id": "n2", "online_status": "", "from_user": {"nickname": "示例用户B"}},
            {"notice_id": "n3", "online_status": "", "from_user": {"nickname": "老朋友"}},
        ]
        dbrowse.enrich_notifications_with_online_status(
            items,
            {
                "示例用户A\n朋友": "1小时前在线",
                "示例用户B 朋友": "5分钟前活跃",
                "老朋友": "刚刚在线",
            },
        )
        self.assertEqual(items[0]["online_status"], "1小时前在线")
        self.assertEqual(items[1]["online_status"], "5分钟前活跃")
        self.assertEqual(items[2]["online_status"], "刚刚在线")

        # 2. _read_notifications_dom_online_map scans div.dGX2pCQi / active regex & returns dict safely
        captured_exprs = []
        fake_cdp = _FakeCDPClient("https://www.douyin.com/user/self")
        pump_log = []

        def _rec_pump(duration=0.25):
            pump_log.append(duration)

        def _fake_eval(expr, **kw):
            captured_exprs.append(expr)
            if "dGX2pCQi" in expr:
                return {"互动用户A": "1小时前在线", "互动用户B": "12分钟前活跃"}
            return True

        fake_cdp.pump_events = _rec_pump
        fake_cdp.eval_js = _fake_eval

        class _FakeNotifOnlineNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["notice"]:
                    self.payloads["notice"].append({
                        "status_code": 0,
                        "total_unread": 1,
                        "notice_list_v2": [
                            {
                                "nid_str": "nid_on_1",
                                "type": 31,
                                "create_time": 1700002000,
                                "has_read": False,
                                "comment": {
                                    "from_user": {"nickname": "互动用户A", "sec_uid": "MS4wLjAB_a1"},
                                    "comment": {"cid": "7000000000000000601", "text": "不错", "aweme_id": "7000000000000000008"},
                                    "aweme": {"aweme_id": "7000000000000000008", "aweme_type": 0},
                                },
                            },
                            {
                                "nid_str": "nid_on_2",
                                "type": 41,
                                "create_time": 1700002100,
                                "has_read": True,
                                "digg": {
                                    "from_user": [{"nickname": "互动用户B", "sec_uid": "MS4wLjAB_b1"}],
                                    "aweme": {"aweme_id": "7000000000000000008", "aweme_type": 0},
                                },
                            },
                        ],
                    })

        ns = argparse.Namespace(category="all", limit=20, unread_only=False, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeNotifOnlineNet), \
             mock.patch.object(dbrowse, "_trigger_notifications_panel", return_value={"found": True, "panel_opened": True, "attempts": 1}), \
             mock.patch.object(dbrowse.time, "sleep", return_value=None):
            res, code = dbrowse.run_notifications(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertIn(0.60, pump_log)
        self.assertTrue(any("dGX2pCQi" in e and "前(?:在线|活跃)" in e for e in captured_exprs))
        self.assertEqual(res["items"][0]["online_status"], "1小时前在线")
        self.assertEqual(res["items"][1]["online_status"], "12分钟前活跃")

    def test_wrap_handler_and_follow_handler_emit_json_on_unhandled_exception(self):
        # 1. _wrap_handler catches unhandled fn() exception -> valid JSON on stdout + EXIT_RUNTIME_ERR
        def _boom(_args):
            raise RuntimeError("cdp websocket reset by peer")

        handler = dbrowse._wrap_handler("feed", _boom)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
            handler(argparse.Namespace(no_lock=True))
        self.assertEqual(cm.exception.code, cdpmod.EXIT_RUNTIME_ERR)
        payload = json.loads(buf.getvalue().strip())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "runtime_error")
        self.assertIn("cdp websocket reset by peer", payload["detail"])

        # 2. _wrap_handler catches ensure_locked exception too
        buf_lock = io.StringIO()
        with mock.patch.object(dbrowse.cdpmod, "ensure_locked", side_effect=OSError("lock exec failed")), \
             contextlib.redirect_stdout(buf_lock), \
             self.assertRaises(SystemExit) as cm_lock:
            handler(argparse.Namespace(no_lock=False))
        self.assertEqual(cm_lock.exception.code, cdpmod.EXIT_RUNTIME_ERR)
        payload_lock = json.loads(buf_lock.getvalue().strip())
        self.assertFalse(payload_lock["ok"])
        self.assertEqual(payload_lock["error"], "runtime_error")
        self.assertIn("lock exec failed", payload_lock["detail"])

        # 3. _follow_handler catches unhandled run_follow exception -> valid JSON on stdout + EXIT_RUNTIME_ERR
        buf_f = io.StringIO()
        f_args = argparse.Namespace(
            target="MS4wLjABAAAA_target_01",
            unfollow=False,
            send=False,
            task_id="",
            no_lock=True,
        )
        with mock.patch.object(dbrowse, "run_follow", side_effect=TimeoutError("cdp eval timeout")), \
             contextlib.redirect_stdout(buf_f), \
             self.assertRaises(SystemExit) as cm_f:
            dbrowse._follow_handler(f_args)
        self.assertEqual(cm_f.exception.code, cdpmod.EXIT_RUNTIME_ERR)
        payload_f = json.loads(buf_f.getvalue().strip())
        self.assertFalse(payload_f["ok"])
        self.assertEqual(payload_f["action"], "follow")
        self.assertEqual(payload_f["error"], "runtime_error")
        self.assertIn("cdp eval timeout", payload_f["detail"])


if __name__ == "__main__":
    unittest.main()
