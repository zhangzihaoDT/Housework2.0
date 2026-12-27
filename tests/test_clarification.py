import unittest

from app.clarification_service import (
    PendingClarification,
    clear_all_pending,
    consume_first_request,
    format_clarification,
    get_pending,
    interpret_pending_reply,
    set_pending,
)
from app.schemas import ClarificationRequest, ParsedChoreTask, ParsedIncomingMessage


def candidate(code, bucket="清洁打扫"):
    return ParsedChoreTask(task_code=code, task_type=bucket, evidence="原文")


def make_pending(candidates):
    return PendingClarification(
        original_message_id="m1",
        original_text="原文",
        requests=[
            ClarificationRequest(
                quote="原文",
                candidates=candidates,
                reason="ambiguous_action",
            )
        ],
        created_at=0,
        expires_at=9999999999,
    )


class ClarificationTests(unittest.TestCase):
    def setUp(self):
        clear_all_pending()

    def test_single_candidate_confirmation_and_cancel(self):
        pending = make_pending([candidate("wash_dishes", "洗碗")])
        decision = interpret_pending_reply("确认", pending)
        self.assertEqual(decision.kind, "confirm")
        self.assertEqual(decision.candidate.task_code, "wash_dishes")

        decision = interpret_pending_reply("算了", pending)
        self.assertEqual(decision.kind, "cancel")

    def test_multiple_candidates_require_choice(self):
        pending = make_pending([candidate("brush_toilet"), candidate("clean_sink")])
        self.assertEqual(interpret_pending_reply("对", pending).kind, "choose")

        decision = interpret_pending_reply("2", pending)
        self.assertEqual(decision.kind, "confirm")
        self.assertEqual(decision.candidate.task_code, "clean_sink")

        decision = interpret_pending_reply("第二个", pending)
        self.assertEqual(decision.kind, "confirm")
        self.assertEqual(decision.candidate.task_code, "clean_sink")

        decision = interpret_pending_reply("刷马桶", pending)
        self.assertEqual(decision.kind, "confirm")
        self.assertEqual(decision.candidate.task_code, "brush_toilet")

        self.assertEqual(interpret_pending_reply("9", pending).kind, "choose")

    def test_unrelated_message_is_treated_as_new_message(self):
        pending = make_pending([candidate("brush_toilet")])
        decision = interpret_pending_reply("我洗了碗", pending)
        self.assertEqual(decision.kind, "new_message")

    def test_question_format(self):
        single = format_clarification(
            ClarificationRequest(candidates=[candidate("wash_dishes", "洗碗")])
        )
        self.assertIn("确认", single)
        self.assertIn("取消", single)

        multiple = format_clarification(
            ClarificationRequest(candidates=[candidate("brush_toilet"), candidate("clean_sink")])
        )
        self.assertIn("1. 刷马桶", multiple)
        self.assertIn("2. 清理洗手台", multiple)
        self.assertIn("回复编号", multiple)

    def test_pending_is_keyed_by_sender_and_advances_requests(self):
        msg = ParsedIncomingMessage(
            message_id="m1",
            chat_id="c1",
            sender_open_id="u1",
            raw_text="原文",
            receive_id_type="open_id",
            receive_id="u1",
        )
        other = msg.model_copy(update={"sender_open_id": "u2"})
        requests = [
            ClarificationRequest(candidates=[candidate("brush_toilet")]),
            ClarificationRequest(candidates=[candidate("clean_sink")]),
        ]
        set_pending(msg, requests, "原文")
        self.assertIsNotNone(get_pending(msg))
        self.assertIsNone(get_pending(other))

        pending = get_pending(msg)
        consume_first_request(msg, pending)
        remaining = get_pending(msg)
        self.assertIsNotNone(remaining)
        self.assertEqual(remaining.requests[0].candidates[0].task_code, "clean_sink")


if __name__ == "__main__":
    unittest.main()
