import json
import unittest

from app.chore_service import calculate_total_points
from app.chore_taxonomy import SUPPORTED_TASK_CODES, format_prompt_catalog
from app.llm_parser import LLMParser, SYSTEM_PROMPT


def clause(
    quote,
    *,
    decision="accept",
    actor="self",
    completion="completed",
    polarity="positive",
    task_code="wash_dishes",
    count=1,
    **extra,
):
    return {
        "quote": quote,
        "actor": actor,
        "completion": completion,
        "polarity": polarity,
        "decision": decision,
        "task_code": task_code,
        "count": count,
        "confidence": 0.95,
        "reason": "test",
        **extra,
    }


class ParserContractTests(unittest.TestCase):
    def setUp(self):
        self.parser = LLMParser.__new__(LLMParser)
        self.codes = set(SUPPORTED_TASK_CODES)

    def parse(self, clauses, source):
        content = json.dumps({"clauses": clauses}, ensure_ascii=False)
        return self.parser._parse_response(content, self.codes, source)

    def test_prompt_contains_all_leaf_codes(self):
        prompt = SYSTEM_PROMPT.replace("__TASK_CATALOG__", format_prompt_catalog())
        self.assertNotIn("__TASK_CATALOG__", prompt)
        for code in SUPPORTED_TASK_CODES:
            self.assertIn(f"`{code}`", prompt)

    def test_different_leaf_actions_in_same_bucket_score_separately(self):
        source = "擦了桌子又刷了马桶"
        result = self.parse(
            [
                clause("擦了桌子", task_code="wipe_surface"),
                clause("刷了马桶", task_code="brush_toilet"),
            ],
            source,
        )

        self.assertFalse(result.failed)
        self.assertEqual(
            [task.task_code for task in result.tasks],
            ["wipe_surface", "brush_toilet"],
        )
        self.assertTrue(all(task.task_type == "清洁打扫" for task in result.tasks))
        self.assertEqual(calculate_total_points(result.tasks), 2)

    def test_same_leaf_is_not_double_counted_by_duplicate_clauses(self):
        source = "擦了桌子又擦了灶台"
        result = self.parse(
            [
                clause("擦了桌子", task_code="wipe_surface"),
                clause("擦了灶台", task_code="wipe_surface"),
            ],
            source,
        )
        self.assertEqual(len(result.tasks), 1)

    def test_explicit_count_is_respected_and_capped(self):
        source = "我拖了两次地"
        result = self.parse([clause(source, task_code="mop_floor", count=2)], source)
        self.assertEqual(len(result.tasks), 2)
        self.assertFalse(result.failed)

        result = self.parse([clause(source, task_code="mop_floor", count=99)], source)
        self.assertEqual(len(result.tasks), 3)

    def test_other_actor_never_scores_even_if_model_said_accept(self):
        source = "我妈洗了碗"
        result = self.parse([clause(source, actor="other", reason="other_actor")], source)
        self.assertEqual(result.tasks, [])
        self.assertTrue(any("other_actor" in item for item in result.ignored))

    def test_incomplete_or_negative_never_scores_even_if_model_said_accept(self):
        source = "我正在洗碗"
        for completion in ("in_progress", "partial", "planned", "not_done"):
            result = self.parse([clause(source, completion=completion, reason=completion)], source)
            self.assertEqual(result.tasks, [], completion)

        result = self.parse([clause(source, polarity="negative", reason="negative")], source)
        self.assertEqual(result.tasks, [])

    def test_clarification_keeps_valid_candidates_only(self):
        source = "收拾好了"
        result = self.parse(
            [
                clause(
                    source,
                    decision="clarify",
                    task_code="",
                    candidates=["tidy_room", "organize_items", "not_a_code", "tidy_room"],
                    reason="ambiguous_action",
                )
            ],
            source,
        )
        self.assertFalse(result.failed)
        self.assertEqual(result.tasks, [])
        self.assertTrue(result.need_confirm)
        self.assertEqual(len(result.clarifications), 1)
        self.assertEqual(
            [task.task_code for task in result.clarifications[0].candidates],
            ["tidy_room", "organize_items"],
        )

    def test_clarification_is_kept_even_when_model_fields_are_not_completed(self):
        source = "我正在收拾房间"
        result = self.parse(
            [
                clause(
                    source,
                    decision="clarify",
                    completion="in_progress",
                    task_code="",
                    candidates=["tidy_room"],
                    reason="in_progress",
                )
            ],
            source,
        )
        self.assertEqual(result.tasks, [])
        self.assertTrue(result.need_confirm)
        self.assertEqual(len(result.clarifications), 1)
        self.assertEqual(result.clarifications[0].reason, "in_progress")

    def test_bare_task_clarification_is_kept(self):
        source = "洗碗"
        result = self.parse(
            [
                clause(
                    source,
                    decision="clarify",
                    actor="unclear",
                    completion="none",
                    task_code="",
                    candidates=["wash_dishes"],
                    reason="bare_task_name",
                )
            ],
            source,
        )
        self.assertFalse(result.failed)
        self.assertEqual(result.tasks, [])
        self.assertTrue(result.need_confirm)
        self.assertEqual(len(result.clarifications), 1)
        self.assertEqual(
            [task.task_code for task in result.clarifications[0].candidates],
            ["wash_dishes"],
        )

    def test_unsupported_is_kept_out_of_scored_tasks(self):
        source = "我买了菜"
        result = self.parse(
            [
                clause(
                    source,
                    decision="unsupported",
                    task_code="",
                    reason="unsupported_chore",
                )
            ],
            source,
        )
        self.assertEqual(result.tasks, [])
        self.assertTrue(any("unsupported_chore" in item for item in result.ignored))

    def test_invalid_code_or_quote_is_parse_failure(self):
        result = self.parse([clause("我洗了碗", task_code="invented_code")], "我洗了碗")
        self.assertTrue(result.failed)

        result = self.parse([clause("模型自己编的原文", task_code="wash_dishes")], "我洗了碗")
        self.assertTrue(result.failed)

        result = self.parse([{"quote": "我洗了碗", "decision": "accept"}], "我洗了碗")
        self.assertTrue(result.failed)


if __name__ == "__main__":
    unittest.main()
