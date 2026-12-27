import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app import query_service
from app.query_service import classify_intent, handle_recent_summary
from app.schemas import ParsedIncomingMessage


class FakeBitable:
    is_configured = True

    def __init__(self, records):
        self.records = records
        self.calls = []

    async def find_chore_records_by_time_range(self, start_ms, end_ms):
        self.calls.append((start_ms, end_ms))
        return self.records


class FakeFeishu:
    def __init__(self):
        self.messages = []

    async def send_text_message(self, receive_id_type, receive_id, text):
        self.messages.append(text)
        return {"code": 0}


def make_message(text):
    return ParsedIncomingMessage(
        message_id="query-message",
        chat_id="chat-1",
        sender_open_id="user-1",
        raw_text=text,
        receive_id_type="open_id",
        receive_id="user-1",
    )


class QueryIntentTests(unittest.TestCase):
    def setUp(self):
        self.max_days = patch.object(query_service.settings, "recent_query_max_days", 30)
        self.max_days.start()

    def tearDown(self):
        self.max_days.stop()

    def test_chinese_days_and_recent_summary_intent(self):
        self.assertEqual(
            classify_intent("最近三天的家务积分情况"),
            {"type": "recent_summary", "days": 3},
        )
        self.assertEqual(
            classify_intent("近三天家务汇总"),
            {"type": "recent_summary", "days": 3},
        )
        self.assertEqual(
            classify_intent("近 10 日家务积分情况"),
            {"type": "recent_summary", "days": 10},
        )
        self.assertEqual(
            classify_intent("最近十日家务汇总"),
            {"type": "recent_summary", "days": 10},
        )
        self.assertEqual(
            classify_intent("最近二十天积分排行"),
            {"type": "recent_summary", "days": 20},
        )
        self.assertEqual(
            classify_intent("最近三十一天得分"),
            {"type": "recent_summary", "days": 30},
        )

    def test_personal_detail_query_is_not_changed(self):
        self.assertEqual(
            classify_intent("最近3天我都做了哪些家务"),
            {"type": "recent_chores", "days": 3},
        )
        self.assertEqual(
            classify_intent("最近三天累计做了哪些家务"),
            {"type": "recent_chores", "days": 3},
        )


class RecentSummaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = datetime(2026, 12, 27, 16, 0, tzinfo=timezone(timedelta(hours=8)))
        self.feishu = FakeFeishu()

    async def run_summary(self, records):
        self.bitable = FakeBitable(records)
        msg = make_message("最近三天的家务积分情况")
        with (
            patch.object(query_service, "bitable_client", self.bitable),
            patch.object(query_service, "feishu_client", self.feishu),
            patch.object(query_service, "now_local", return_value=self.now),
            patch.object(
                query_service,
                "get_member_map",
                return_value={"ou_a": "Alice", "ou_b": "Bob", "ou_c": "Carol"},
            ),
        ):
            reply = await handle_recent_summary(msg, 3)
        return reply

    async def test_summary_matches_biweekly_ranking_style(self):
        reply = await self.run_summary(
            [
                {"fields": {"member_name": "Alice", "points": 1}},
                {"fields": {"member_name": "Alice", "points": 1}},
                {"fields": {"member_name": [{"name": "Bob"}], "points": [1]}},
            ]
        )

        expected = (
            "🏆 近 3 天家务积分汇总\n"
            "统计范围：2026年12月24日 16:00—2026年12月27日 16:00\n"
            "\n"
            "🥇 Alice　2 分\n"
            "🥈 Bob　1 分\n"
            "🥉 Carol　0 分\n"
            "\n"
            "共完成 3 项家务，累计 3 分"
        )
        self.assertEqual(reply, expected)
        self.assertEqual(self.feishu.messages, [expected])
        start_ms, end_ms = self.bitable.calls[0]
        self.assertEqual(end_ms - start_ms, 3 * 24 * 60 * 60 * 1000)
        self.assertEqual(end_ms, int(self.now.timestamp() * 1000))

    async def test_empty_summary(self):
        reply = await self.run_summary([])
        self.assertEqual(
            reply,
            "近 3 天没有家务积分记录。\n统计范围：2026年12月24日 16:00—2026年12月27日 16:00",
        )


if __name__ == "__main__":
    unittest.main()
