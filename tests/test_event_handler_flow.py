import unittest
from unittest.mock import AsyncMock, patch

from app import event_handler
from app.bookkeeping_clarification import (
    clear_all_bookkeeping_pending,
    get_bookkeeping_pending,
)
from app.clarification_service import clear_all_pending, get_pending
from app.schemas import (
    BookkeepingEvent,
    BookkeepingParseResult,
    ClarificationRequest,
    LLMParseResult,
    ParsedChoreTask,
    ParsedIncomingMessage,
)


class FakeBitable:
    def __init__(self):
        self.is_configured = True
        self.is_bookkeeping_configured = True
        self.raw_inputs = []
        self.chore_records = []
        self.family_bills = []
        self.existing_bill_sequences = {}

    async def find_raw_input_by_message_id(self, message_id):
        return False

    async def append_raw_input(self, **kwargs):
        self.raw_inputs.append(kwargs)
        return {"code": 0}

    async def append_chore_records(self, **kwargs):
        self.chore_records.append(kwargs)
        return [{"code": 0} for _ in kwargs["tasks"]]

    async def find_family_bill_source_sequences(self, message_id):
        return set(self.existing_bill_sequences.get(message_id, set()))

    async def append_family_bill_record(self, fields):
        self.family_bills.append(fields)
        self.existing_bill_sequences.setdefault(fields["来源消息ID"], set()).add(fields["来源序号"])
        return {"code": 0}


class FakeFeishu:
    def __init__(self):
        self.sent = []

    async def send_text_message(self, receive_id_type, receive_id, text):
        self.sent.append(text)
        return {"code": 0}


def message(message_id, text, *, receive_id_type="open_id"):
    return ParsedIncomingMessage(
        message_id=message_id,
        chat_id="chat-1",
        sender_open_id="user-1",
        raw_text=text,
        receive_id_type=receive_id_type,
        receive_id="user-1" if receive_id_type == "open_id" else "chat-1",
    )


def bill_event(
    quote,
    *,
    decision="write",
    direction="expense",
    amount="126.5",
    item="盒马买菜",
    category="吃",
    missing=None,
):
    return BookkeepingEvent(
        quote=quote,
        actor="self",
        completion="completed",
        decision=decision,
        direction=direction,
        amount=amount,
        item=item,
        category=category,
        missing=missing or [],
        reason="test",
        confidence=0.95,
    )


class EventHandlerFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear_all_pending()
        clear_all_bookkeeping_pending()
        event_handler._processed_message_ids.clear()
        self.bitable = FakeBitable()
        self.feishu = FakeFeishu()
        self.bitable_patch = patch.object(event_handler, "bitable_client", self.bitable)
        self.feishu_patch = patch.object(event_handler, "feishu_client", self.feishu)
        self.bitable_patch.start()
        self.feishu_patch.start()

    def tearDown(self):
        self.bitable_patch.stop()
        self.feishu_patch.stop()
        clear_all_pending()
        clear_all_bookkeeping_pending()

    async def test_ambiguous_message_then_number_confirms_without_second_llm_call(self):
        candidates = [
            ParsedChoreTask(
                task_code="tidy_room",
                task_type="整理收纳",
                evidence="收拾好了",
            ),
            ParsedChoreTask(
                task_code="organize_items",
                task_type="整理收纳",
                evidence="收拾好了",
            ),
        ]
        ambiguous = LLMParseResult(
            need_confirm=True,
            clarifications=[
                ClarificationRequest(
                    quote="收拾好了",
                    candidates=candidates,
                    reason="ambiguous_action",
                )
            ],
            raw_response="ambiguous",
        )
        parse = AsyncMock(return_value=ambiguous)
        with patch.object(event_handler.llm_parser, "parse_chore_text", parse):
            reply = await event_handler.handle_chore_message(message("m1", "收拾好了"))
            self.assertIn("1. 整理房间", reply)
            self.assertIn("2. 整理收纳", reply)
            self.assertEqual(self.bitable.chore_records, [])
            self.assertIsNotNone(get_pending(message("m1", "收拾好了")))

            reply = await event_handler.handle_chore_message(message("m2", "2"))
            self.assertIn("已记录 1 项家务", reply)
            self.assertEqual(parse.await_count, 1)
            self.assertEqual(len(self.bitable.chore_records), 1)
            chosen = self.bitable.chore_records[0]["tasks"]
            self.assertEqual([task.task_code for task in chosen], ["organize_items"])
            self.assertEqual(self.bitable.raw_inputs[-1]["status"], "parsed")
            self.assertEqual(self.bitable.raw_inputs[-1]["chore_text"], "收拾好了")
            self.assertIsNone(get_pending(message("m2", "2")))

    async def test_single_candidate_can_be_confirmed_or_cancelled(self):
        candidate = ParsedChoreTask(
            task_code="brush_toilet",
            task_type="清洁打扫",
            evidence="打扫了一下",
        )
        ambiguous = LLMParseResult(
            need_confirm=True,
            clarifications=[ClarificationRequest(quote="打扫了一下", candidates=[candidate])],
        )
        parse = AsyncMock(return_value=ambiguous)
        with patch.object(event_handler.llm_parser, "parse_chore_text", parse):
            await event_handler.handle_chore_message(message("m10", "打扫了一下"))
            reply = await event_handler.handle_chore_message(message("m11", "确认"))
            self.assertIn("刷马桶", reply)
            self.assertEqual(len(self.bitable.chore_records), 1)

            await event_handler.handle_chore_message(message("m12", "打扫了一下"))
            reply = await event_handler.handle_chore_message(message("m13", "取消"))
            self.assertEqual(reply, "好的，这条不记。")
            self.assertEqual(len(self.bitable.chore_records), 1)
            self.assertIsNone(get_pending(message("m13", "取消")))

    async def test_bare_task_context_depends_on_chat_type(self):
        empty = LLMParseResult(ignored=["non_chore：test"])
        parse = AsyncMock(return_value=empty)
        with patch.object(event_handler.llm_parser, "parse_chore_text", parse):
            await event_handler.handle_chore_message(
                message("m20", "洗碗", receive_id_type="open_id")
            )
            self.assertTrue(parse.await_args.kwargs["allow_bare_task"])

            await event_handler.handle_chore_message(
                message("m21", "洗碗", receive_id_type="chat_id")
            )
            self.assertFalse(parse.await_args.kwargs["allow_bare_task"])

    async def test_failed_llm_uses_leaf_rule_fallback(self):
        failed = LLMParseResult(need_confirm=True, failed=True, raw_response="timeout")
        parse = AsyncMock(return_value=failed)
        with patch.object(event_handler.llm_parser, "parse_chore_text", parse):
            reply = await event_handler.handle_chore_message(message("m30", "擦了桌子又刷了马桶"))
        self.assertIn("已记录 2 项家务", reply)
        self.assertEqual(len(self.bitable.chore_records), 1)
        self.assertEqual(
            [task.task_code for task in self.bitable.chore_records[0]["tasks"]],
            ["wipe_surface", "brush_toilet"],
        )

    async def test_mixed_message_scores_clear_part_and_asks_about_ambiguous_part(self):
        task = ParsedChoreTask(task_code="wash_dishes", task_type="洗碗", evidence="我洗了碗")
        clarification = ClarificationRequest(
            quote="收拾好了",
            candidates=[
                ParsedChoreTask(task_code="tidy_room", task_type="整理收纳", evidence="收拾好了")
            ],
        )
        mixed = LLMParseResult(
            tasks=[task],
            ignored=["地还没拖：not_done"],
            need_confirm=True,
            clarifications=[clarification],
        )
        parse = AsyncMock(return_value=mixed)
        with patch.object(event_handler.llm_parser, "parse_chore_text", parse):
            reply = await event_handler.handle_chore_message(
                message("m40", "我洗了碗，收拾好了，地还没拖")
            )
        self.assertIn("已记录 1 项家务", reply)
        self.assertIn("其余内容未计入家务积分", reply)
        self.assertIn("整理房间", reply)
        self.assertEqual(len(self.bitable.chore_records), 1)
        self.assertEqual(self.bitable.chore_records[0]["tasks"][0].task_code, "wash_dishes")
        self.assertEqual(self.bitable.raw_inputs[-1]["status"], "parsed")
        self.assertIsNotNone(get_pending(message("m40", "我洗了碗，收拾好了，地还没拖")))

    async def test_chinese_recent_summary_query_is_routed_without_llm(self):
        summary = AsyncMock(return_value="🏆 近 3 天家务积分汇总")
        parse = AsyncMock()
        with (
            patch.object(event_handler.settings, "query_enabled", True),
            patch.object(event_handler, "handle_recent_summary", summary),
            patch.object(event_handler.llm_parser, "parse_chore_text", parse),
        ):
            reply = await event_handler.handle_chore_message(
                message("m50", "最近三天的家务积分情况")
            )
        self.assertEqual(reply, "🏆 近 3 天家务积分汇总")
        self.assertEqual(summary.await_args.args[1], 3)
        parse.assert_not_awaited()

    async def test_bookkeeping_only_message_appends_family_bill(self):
        bill = bill_event("盒马买菜126.5")
        book_parse = AsyncMock(
            return_value=BookkeepingParseResult(events=[bill], raw_response="bill")
        )
        chore_parse = AsyncMock(return_value=LLMParseResult(ignored=["non_chore：test"]))
        with (
            patch.object(event_handler.settings, "bookkeeping_enabled", True),
            patch.object(event_handler.settings, "feishu_table_family_bills", "tbl-bill"),
            patch.object(event_handler.llm_parser, "parse_chore_text", chore_parse),
            patch.object(
                event_handler.bookkeeping_parser,
                "parse_bookkeeping_text",
                book_parse,
            ),
            patch("app.bookkeeping_service.get_sender_payer", return_value="何宝"),
        ):
            reply = await event_handler.handle_chore_message(message("bill-1", "盒马买菜126.5"))

        self.assertIn("已记账：", reply)
        self.assertIn("支出 ¥126.50", reply)
        self.assertIn("分类：吃", reply)
        self.assertEqual(len(self.bitable.family_bills), 1)
        fields = self.bitable.family_bills[0]
        self.assertEqual(fields["金额"], 126.5)
        self.assertEqual(fields["项目"], "盒马买菜")
        self.assertEqual(fields["分类"], "吃")
        self.assertEqual(fields["支出方"], "何宝")
        self.assertEqual(fields["来源消息ID"], "bill-1")
        self.assertEqual(fields["来源序号"], 1)
        last_raw = self.bitable.raw_inputs[-1]
        self.assertEqual(last_raw["capability"], "bookkeeping")
        self.assertEqual(last_raw["status"], "parsed")
        self.assertEqual(last_raw["chore_text"], "")
        book_parse.assert_awaited_once_with("盒马买菜126.5")
        chore_parse.assert_awaited_once()

    async def test_missing_amount_asks_then_writes_after_supplement(self):
        clarification = bill_event(
            "昨天买菜花了点钱",
            decision="clarify",
            amount=None,
            item="买菜",
            category=None,
            missing=["amount"],
        )
        completed = bill_event(
            "昨天买菜花了点钱",
            amount="100",
            item="买菜",
            category="吃",
        )
        book_parse = AsyncMock(
            side_effect=[
                BookkeepingParseResult(events=[clarification]),
                BookkeepingParseResult(events=[completed]),
            ]
        )
        chore_parse = AsyncMock(return_value=LLMParseResult(ignored=["non_chore：test"]))
        with (
            patch.object(event_handler.settings, "bookkeeping_enabled", True),
            patch.object(event_handler.settings, "feishu_table_family_bills", "tbl-bill"),
            patch.object(event_handler.llm_parser, "parse_chore_text", chore_parse),
            patch.object(
                event_handler.bookkeeping_parser,
                "parse_bookkeeping_text",
                book_parse,
            ),
            patch("app.bookkeeping_service.get_sender_payer", return_value="绿宝"),
        ):
            reply = await event_handler.handle_chore_message(message("bill-2", "昨天买菜花了点钱"))
            self.assertIn("具体金额是多少元", reply)
            self.assertEqual(self.bitable.family_bills, [])
            self.assertIsNotNone(get_bookkeeping_pending(message("bill-2", "昨天买菜花了点钱")))
            self.assertEqual(self.bitable.raw_inputs[-1]["status"], "need_confirm")

            reply = await event_handler.handle_chore_message(message("bill-3", "100"))

        self.assertIn("已记账", reply)
        self.assertEqual(len(self.bitable.family_bills), 1)
        self.assertEqual(self.bitable.family_bills[0]["金额"], 100.0)
        self.assertEqual(self.bitable.family_bills[0]["来源消息ID"], "bill-3")
        self.assertIn("用户补充：100", book_parse.await_args_list[1].args[0])
        self.assertEqual(chore_parse.await_count, 1)
        self.assertIsNone(get_bookkeeping_pending(message("bill-3", "100")))

    async def test_bookkeeping_clarification_can_be_cancelled(self):
        clarification = bill_event(
            "昨天买菜花了点钱",
            decision="clarify",
            amount=None,
            missing=["amount"],
        )
        book_parse = AsyncMock(return_value=BookkeepingParseResult(events=[clarification]))
        chore_parse = AsyncMock(return_value=LLMParseResult())
        with (
            patch.object(event_handler.settings, "bookkeeping_enabled", True),
            patch.object(event_handler.settings, "feishu_table_family_bills", "tbl-bill"),
            patch.object(event_handler.llm_parser, "parse_chore_text", chore_parse),
            patch.object(
                event_handler.bookkeeping_parser,
                "parse_bookkeeping_text",
                book_parse,
            ),
        ):
            await event_handler.handle_chore_message(message("bill-4", "昨天买菜花了点钱"))
            reply = await event_handler.handle_chore_message(message("bill-5", "取消"))
        self.assertEqual(reply, "好的，不记这笔账。")
        self.assertEqual(self.bitable.family_bills, [])
        self.assertEqual(book_parse.await_count, 1)
        self.assertIsNone(get_bookkeeping_pending(message("bill-5", "取消")))
        self.assertEqual(self.bitable.raw_inputs[-1]["capability"], "bookkeeping")

    async def test_mixed_message_records_chore_and_bookkeeping_once(self):
        chore = ParsedChoreTask(
            task_code="wash_dishes",
            task_type="洗碗",
            evidence="我洗了碗",
        )
        bill = bill_event("买菜花了35", amount="35", item="买菜", category="吃")
        chore_parse = AsyncMock(return_value=LLMParseResult(tasks=[chore], raw_response="chore"))
        book_parse = AsyncMock(
            return_value=BookkeepingParseResult(events=[bill], raw_response="bill")
        )
        with (
            patch.object(event_handler.settings, "bookkeeping_enabled", True),
            patch.object(event_handler.settings, "feishu_table_family_bills", "tbl-bill"),
            patch.object(event_handler.llm_parser, "parse_chore_text", chore_parse),
            patch.object(
                event_handler.bookkeeping_parser,
                "parse_bookkeeping_text",
                book_parse,
            ),
        ):
            reply = await event_handler.handle_chore_message(
                message("mixed-1", "我洗了碗，买菜花了35")
            )
        self.assertIn("已记录 1 项家务", reply)
        self.assertIn("已记账", reply)
        self.assertEqual(len(self.bitable.chore_records), 1)
        self.assertEqual(len(self.bitable.family_bills), 1)
        self.assertEqual(self.bitable.family_bills[0]["金额"], 35.0)
        self.assertEqual(self.bitable.raw_inputs[-1]["capability"], "both")
        self.assertEqual(len(self.bitable.raw_inputs), 1)

    async def test_chore_pending_and_bookkeeping_pending_do_not_overwrite(self):
        source = "我收拾好了，昨天买菜花了点钱"
        chore_pending = LLMParseResult(
            need_confirm=True,
            clarifications=[
                ClarificationRequest(
                    quote="我收拾好了",
                    candidates=[
                        ParsedChoreTask(
                            task_code="tidy_room",
                            task_type="整理收纳",
                            evidence="我收拾好了",
                        )
                    ],
                )
            ],
        )
        bill_clarification = bill_event(
            "昨天买菜花了点钱",
            decision="clarify",
            amount=None,
            item="买菜",
            category=None,
            missing=["amount"],
        )
        bill_done = bill_event(
            "昨天买菜花了点钱",
            amount="100",
            item="买菜",
            category="吃",
        )
        chore_parse = AsyncMock(return_value=chore_pending)
        book_parse = AsyncMock(
            side_effect=[
                BookkeepingParseResult(events=[bill_clarification]),
                BookkeepingParseResult(events=[bill_done]),
            ]
        )
        with (
            patch.object(event_handler.settings, "bookkeeping_enabled", True),
            patch.object(event_handler.settings, "feishu_table_family_bills", "tbl-bill"),
            patch.object(event_handler.llm_parser, "parse_chore_text", chore_parse),
            patch.object(
                event_handler.bookkeeping_parser,
                "parse_bookkeeping_text",
                book_parse,
            ),
        ):
            reply = await event_handler.handle_chore_message(message("both-pending-1", source))
            self.assertIn("整理房间", reply)
            self.assertIn("另外还有一笔账单", reply)
            self.assertIsNotNone(get_pending(message("both-pending-1", source)))
            self.assertIsNotNone(get_bookkeeping_pending(message("both-pending-1", source)))
            self.assertEqual(self.bitable.raw_inputs[-1]["capability"], "both")

            reply = await event_handler.handle_chore_message(message("both-pending-2", "确认"))
            self.assertIn("已记录 1 项家务", reply)
            self.assertIn("具体金额", reply)
            self.assertIsNone(get_pending(message("both-pending-2", "确认")))
            self.assertIsNotNone(get_bookkeeping_pending(message("both-pending-2", "确认")))
            self.assertEqual(chore_parse.await_count, 1)
            self.assertEqual(book_parse.await_count, 1)

            reply = await event_handler.handle_chore_message(message("both-pending-3", "100"))

        self.assertIn("已记账", reply)
        self.assertEqual(len(self.bitable.family_bills), 1)
        self.assertEqual(self.bitable.family_bills[0]["金额"], 100.0)
        self.assertIsNone(get_bookkeeping_pending(message("both-pending-3", "100")))


if __name__ == "__main__":
    unittest.main()
