import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.bookkeeping_service import (
    build_bill_fields,
    format_write_reply,
    write_bill_events,
)
from app.schemas import BookkeepingEvent, ParsedIncomingMessage
from app.time_utils import to_feishu_timestamp_ms


def message(message_id="bill-message"):
    return ParsedIncomingMessage(
        message_id=message_id,
        chat_id="chat-1",
        sender_open_id="user-1",
        raw_text="盒马买菜126.5",
        receive_id_type="open_id",
        receive_id="user-1",
    )


def event(**overrides):
    data = {
        "quote": "盒马买菜126.5",
        "actor": "self",
        "completion": "completed",
        "decision": "write",
        "direction": "expense",
        "amount": "126.5",
        "item": "盒马买菜",
        "category": "吃",
        "occurred_date": None,
        "missing": [],
        "reason": "explicit_expense",
        "confidence": 0.95,
    }
    data.update(overrides)
    return BookkeepingEvent(**data)


class FakeBillTable:
    is_bookkeeping_configured = True

    def __init__(self, existing=None, fail_lookup=False, fail_append=False):
        self.existing = set(existing or ())
        self.fail_lookup = fail_lookup
        self.fail_append = fail_append
        self.appended = []

    async def find_family_bill_source_sequences(self, message_id):
        if self.fail_lookup:
            raise RuntimeError("lookup failed")
        return set(self.existing)

    async def append_family_bill_record(self, fields):
        if self.fail_append:
            raise RuntimeError("append failed")
        self.appended.append(fields)
        self.existing.add(fields["来源序号"])
        return {"code": 0}


class BookkeepingServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.received_at = datetime(2026, 12, 27, 10, 30, tzinfo=timezone(timedelta(hours=8)))

    def test_expense_field_mapping_and_formula_fields_are_not_written(self):
        with patch("app.bookkeeping_service.get_sender_payer", return_value="何宝"):
            fields = build_bill_fields(message(), event(), 1, self.received_at)
        self.assertEqual(fields["项目"], "盒马买菜")
        self.assertEqual(fields["金额"], 126.5)
        self.assertEqual(fields["支出方"], "何宝")
        self.assertEqual(fields["分类"], "吃")
        self.assertEqual(fields["来源消息ID"], "bill-message")
        self.assertEqual(fields["来源序号"], 1)
        self.assertEqual(fields["时间"], to_feishu_timestamp_ms(self.received_at))
        for formula_field in ("收支", "流水", "月份", "父记录"):
            self.assertNotIn(formula_field, fields)

    def test_income_is_negative_and_unknown_category_is_omitted(self):
        item = event(
            direction="income",
            amount="8000",
            item="工资",
            category=None,
        )
        with patch("app.bookkeeping_service.get_sender_payer", return_value="绿宝"):
            fields = build_bill_fields(message(), item, 1, self.received_at)
        self.assertEqual(fields["金额"], -8000.0)
        self.assertNotIn("分类", fields)
        self.assertEqual(fields["支出方"], "绿宝")

    def test_explicit_date_wins_over_received_time(self):
        item = event(occurred_date="2026-12-25")
        with patch("app.bookkeeping_service.get_sender_payer", return_value=None):
            fields = build_bill_fields(message(), item, 2, self.received_at)
        self.assertEqual(
            fields["时间"],
            to_feishu_timestamp_ms(datetime(2026, 12, 25, tzinfo=timezone(timedelta(hours=8)))),
        )
        self.assertNotIn("支出方", fields)

    async def test_append_is_idempotent_by_message_and_sequence(self):
        table = FakeBillTable()
        first = await write_bill_events(
            table,
            message(),
            [event(), event(item="午饭", amount="32")],
            self.received_at,
        )
        self.assertTrue(first.ok)
        self.assertEqual(first.written, 2)
        self.assertEqual([f["来源序号"] for f in table.appended], [1, 2])

        second = await write_bill_events(
            table,
            message(),
            [event(), event(item="午饭", amount="32")],
            self.received_at,
        )
        self.assertTrue(second.ok)
        self.assertEqual(second.written, 0)
        self.assertEqual(second.skipped, 2)
        self.assertEqual(len(table.appended), 2)

    async def test_dedupe_failure_is_fail_closed(self):
        table = FakeBillTable(fail_lookup=True)
        outcome = await write_bill_events(table, message(), [event()], self.received_at)
        self.assertFalse(outcome.ok)
        self.assertEqual(table.appended, [])

    async def test_format_reply(self):
        reply = format_write_reply(
            [
                event(),
                event(
                    direction="income",
                    amount="8000",
                    item="工资",
                    category=None,
                ),
            ]
        )
        self.assertIn("已记账 2 笔", reply)
        self.assertIn("支出 ¥126.50｜盒马买菜｜分类：吃", reply)
        self.assertIn("收入 ¥8000.00｜工资｜分类：未分类", reply)


class PayerMappingTests(unittest.TestCase):
    def test_member_name_alias_is_reused(self):
        from app.bookkeeping_taxonomy import get_sender_payer

        with patch("app.bookkeeping_taxonomy.get_member_name", return_value="HB"):
            self.assertEqual(get_sender_payer("ou_xxx"), "何宝")
        with patch("app.bookkeeping_taxonomy.get_member_name", return_value="LB"):
            self.assertEqual(get_sender_payer("ou_xxx"), "绿宝")
        with patch("app.bookkeeping_taxonomy.get_member_name", return_value="未知"):
            self.assertIsNone(get_sender_payer("ou_xxx"))


if __name__ == "__main__":
    unittest.main()
