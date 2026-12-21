#!/opt/seestars/venv/bin/python
"""Offline unit tests for douyin_chat.py (read-chat parsing, @mention matching, quote-reply matching)."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import douyin_chat as dchat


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

    def test_select_quote_message_candidate(self):
        msgs = [
            {"box_idx": 3, "msg_id": "7000000000000000101", "sender": "示例账号", "is_from_me": True, "text": "早安"},
            {"box_idx": 2, "msg_id": "7000000000000000102", "sender": "示例群主", "is_from_me": False, "text": "", "share": {"aweme_id": "7000000000000000002", "author": "示例博主A", "title": "示例主题"}},
            {"box_idx": 0, "msg_id": "7000000000000000103", "sender": "示例账号", "is_from_me": True, "text": "这段内容太有意思了"},
        ]
        # Exact msg_id
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "7000000000000000102")["box_idx"], 2)
        # last & last_other
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "last")["box_idx"], 0)
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "last_other")["box_idx"], 2)
        # text snippet & sender:snippet
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "太有意思")["box_idx"], 0)
        self.assertEqual(dchat.select_quote_message_candidate(msgs, "示例群主:示例博主A")["box_idx"], 2)
        self.assertIsNone(dchat.select_quote_message_candidate(msgs, "完全没有的词"))


if __name__ == "__main__":
    unittest.main()
