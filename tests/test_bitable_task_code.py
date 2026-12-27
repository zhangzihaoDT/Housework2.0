import unittest
from unittest.mock import AsyncMock

from app.bitable_client import BitableClient


def bare_client(fields):
    client = BitableClient.__new__(BitableClient)
    client._app_token = "app-token"
    client._table_chore_records = "tbl-chores"
    client._get_table_fields_cached = AsyncMock(return_value=fields)
    client._append_record = AsyncMock(return_value={"code": 0})
    return client


async def append_one(client):
    return await client.append_chore_record(
        message_id="m1",
        chat_id="c1",
        sender_id="u1",
        task_type="洗碗",
        task_code="wash_dishes",
        points=1,
        confidence=0.95,
        evidence="我洗了碗",
        source_text="我洗了碗",
    )


class BitableTaskCodeTests(unittest.IsolatedAsyncioTestCase):
    async def test_task_code_is_written_when_column_exists(self):
        client = bare_client(["task_code"])
        await append_one(client)
        fields = client._append_record.await_args.args[1]
        self.assertEqual(fields["task_code"], "wash_dishes")
        self.assertEqual(fields["task_type"], "洗碗")

    async def test_old_table_without_task_code_still_writes_required_fields(self):
        client = bare_client([])
        await append_one(client)
        fields = client._append_record.await_args.args[1]
        self.assertNotIn("task_code", fields)
        self.assertEqual(fields["task_type"], "洗碗")
        self.assertEqual(fields["points"], 1)


class BitableBookkeepingTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_input_can_write_capability(self):
        client = BitableClient.__new__(BitableClient)
        client._table_raw_inputs = "tbl-raw"
        client._append_record = AsyncMock(return_value={"code": 0})
        result = await client.append_raw_input(
            message_id="m-cap",
            chat_id="c1",
            sender_id="u1",
            raw_text="盒马买菜126.5",
            normalized_text="盒马买菜126.5",
            chore_text="",
            status="parsed",
            received_at=1_700_000_000,
            capability="bookkeeping",
        )
        fields = client._append_record.await_args.args[1]
        self.assertEqual(fields["capability"], "bookkeeping")
        self.assertEqual(fields["chore_text"], "")
        self.assertEqual(result, {"code": 0})

    async def test_find_family_bill_source_sequences(self):
        client = BitableClient.__new__(BitableClient)
        client._app_token = "app-token"
        client._table_family_bills = "tbl-family"
        client._search_records = AsyncMock(
            return_value=[
                {"fields": {"来源消息ID": "m1", "来源序号": 1}},
                {"fields": {"来源消息ID": "m1", "来源序号": [2]}},
                {"fields": {"来源消息ID": "m1", "来源序号": "bad"}},
            ]
        )
        sequences = await client.find_family_bill_source_sequences("m1")
        self.assertEqual(sequences, {1, 2})
        args = client._search_records.await_args.kwargs
        self.assertEqual(args["conditions"][0]["field_name"], "来源消息ID")


if __name__ == "__main__":
    unittest.main()
