import json
import unittest
from datetime import date

from app.bookkeeping_parser import (
    BOOKKEEPING_SYSTEM_PROMPT,
    BookkeepingParser,
)
from app.bookkeeping_rules import looks_like_bookkeeping
from app.bookkeeping_taxonomy import (
    BILL_CATEGORIES,
    format_category_catalog,
    normalize_category,
    normalize_payer,
)


def raw_event(quote="盒马买菜126.5", **overrides):
    event = {
        "quote": quote,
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
    event.update(overrides)
    return event


class BookkeepingParserTests(unittest.TestCase):
    def setUp(self):
        self.parser = BookkeepingParser.__new__(BookkeepingParser)

    def parse(self, events, source):
        return self.parser._parse_response(
            json.dumps({"events": events}, ensure_ascii=False),
            source,
        )

    def test_valid_expense_and_income(self):
        source = "盒马买菜126.5，发工资8000"
        result = self.parse(
            [
                raw_event(),
                raw_event(
                    "发工资8000",
                    direction="income",
                    amount="8000",
                    item="工资",
                    category="获🉐️收入",
                    reason="explicit_income",
                ),
            ],
            source,
        )
        self.assertFalse(result.failed)
        self.assertEqual(len(result.events), 2)
        self.assertEqual(result.events[0].direction, "expense")
        self.assertEqual(result.events[0].amount, "126.5")
        self.assertEqual(result.events[0].category, "吃")
        self.assertEqual(result.events[1].direction, "income")
        self.assertEqual(result.events[1].category, "获🉐️收入")

    def test_missing_amount_becomes_clarification(self):
        source = "昨天买菜花了点钱"
        result = self.parse(
            [
                raw_event(
                    source,
                    amount=None,
                    item="买菜",
                    category="吃",
                    reason="missing_amount",
                )
            ],
            source,
        )
        event = result.events[0]
        self.assertFalse(result.failed)
        self.assertEqual(event.decision, "clarify")
        self.assertEqual(event.missing, ["amount"])
        self.assertEqual(event.reason, "missing_amount")

    def test_missing_direction_becomes_clarification(self):
        source = "转了500"
        result = self.parse(
            [
                raw_event(
                    quote=source,
                    direction="unknown",
                    amount="500",
                    item=None,
                    category=None,
                )
            ],
            source,
        )
        event = result.events[0]
        self.assertEqual(event.decision, "clarify")
        self.assertEqual(event.missing, ["direction"])
        self.assertEqual(event.reason, "missing_direction")

    def test_other_actor_and_planned_are_never_written(self):
        source = "我妈花了50，我打算买电脑5000"
        result = self.parse(
            [
                raw_event(quote="我妈花了50", actor="other", amount="50"),
                raw_event(
                    quote="我打算买电脑5000",
                    completion="planned",
                    amount="5000",
                ),
            ],
            source,
        )
        self.assertEqual([event.decision for event in result.events], ["ignore", "ignore"])

    def test_ambiguous_actor_requires_clarification(self):
        source = "花了50"
        result = self.parse(
            [raw_event(quote=source, actor="unclear", amount="50")],
            source,
        )
        event = result.events[0]
        self.assertEqual(event.decision, "clarify")
        self.assertIn("actor", event.missing)

    def test_invalid_or_ambiguous_category_becomes_null(self):
        source = "买了个东西50"
        result = self.parse(
            [raw_event(quote=source, category="不存在的分类", amount="50")],
            source,
        )
        self.assertEqual(result.events[0].category, None)
        self.assertEqual(result.events[0].decision, "write")
        self.assertEqual(normalize_category("吃"), "吃")
        self.assertIsNone(normalize_category("随便分类"))

    def test_zero_amount_is_not_written(self):
        source = "花了0元"
        result = self.parse([raw_event(quote=source, amount="0", item=None, category=None)], source)
        self.assertEqual(result.events[0].decision, "clarify")
        self.assertEqual(result.events[0].missing, ["amount"])

    def test_quote_must_exist_in_source(self):
        result = self.parse([raw_event("编造的原文")], "盒马买菜126.5")
        self.assertTrue(result.failed)
        self.assertEqual(result.events, [])

    def test_prompt_contains_taxonomy_and_today_variable(self):
        prompt = BOOKKEEPING_SYSTEM_PROMPT.replace(
            "__TODAY__", date(2026, 12, 27).isoformat()
        ).replace("__CATEGORY_CATALOG__", format_category_catalog())
        for category in BILL_CATEGORIES:
            self.assertIn(category, prompt)
        self.assertNotIn("__TODAY__", prompt)
        self.assertNotIn("__CATEGORY_CATALOG__", prompt)

    def test_bookkeeping_trigger_heuristics(self):
        positives = [
            "盒马买菜126.5",
            "花了三十块",
            "午饭30",
            "转了500",
            "发工资了",
            "买猫粮150",
            "昨天买菜花了点钱",
            "记账：午饭",
        ]
        negatives = ["我洗了碗", "我拖了两次地", "今天好累", "这个多少钱", "收到快递"]
        for text in positives:
            self.assertTrue(looks_like_bookkeeping(text), text)
        for text in negatives:
            self.assertFalse(looks_like_bookkeeping(text), text)

    def test_payer_aliases(self):
        self.assertEqual(normalize_payer("LB"), "绿宝")
        self.assertEqual(normalize_payer("hb"), "何宝")
        self.assertEqual(normalize_payer("绿宝"), "绿宝")
        self.assertIsNone(normalize_payer("未知成员"))


if __name__ == "__main__":
    unittest.main()
