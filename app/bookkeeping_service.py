"""家庭记账：字段映射、追加写入、展示回复。"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import logging

from app.bookkeeping_rules import category_or_unclassified, format_event_summary
from app.bookkeeping_taxonomy import (
    get_sender_payer,
    normalize_category,
)
from app.schemas import BookkeepingEvent, ParsedIncomingMessage
from app.time_utils import to_datetime, to_feishu_timestamp_ms

logger = logging.getLogger(__name__)


@dataclass
class BillWriteOutcome:
    ok: bool
    written: int = 0
    skipped: int = 0
    attempted: int = 0
    error: str = ""


def _format_money(amount: str) -> str:
    try:
        return f"¥{Decimal(amount):.2f}"
    except (InvalidOperation, TypeError, ValueError):
        return "¥?"


def format_write_reply(events: list[BookkeepingEvent]) -> str:
    if not events:
        return ""
    heading = "已记账：" if len(events) == 1 else f"已记账 {len(events)} 笔："
    lines = [heading]
    for event in events:
        direction = "支出" if event.direction == "expense" else "收入"
        item = format_event_summary(event)
        category = category_or_unclassified(event.category)
        lines.append(
            f"- {direction} {_format_money(event.amount or '0')}｜{item}｜分类：{category}"
        )
    return "\n".join(lines)


def _item_value(event: BookkeepingEvent) -> str:
    item = (event.item or "").strip()
    if item:
        return item[:200]
    quote = (event.quote or "").strip()
    if quote:
        return quote[:200]
    return "未命名收入" if event.direction == "income" else "未命名支出"


def build_bill_fields(
    msg: ParsedIncomingMessage,
    event: BookkeepingEvent,
    sequence: int,
    received_at,
) -> dict:
    """把已通过校验的记账事件转换成家庭账单表的字段。"""
    if event.decision != "write":
        raise ValueError("only write events can be appended")
    if event.direction not in {"expense", "income"}:
        raise ValueError("write event requires a known direction")

    amount = Decimal(event.amount or "")
    if event.direction == "income":
        amount = -amount

    if event.occurred_date:
        try:
            date.fromisoformat(event.occurred_date)
            time_value = event.occurred_date
        except ValueError:
            time_value = received_at
    else:
        time_value = received_at

    fields: dict = {
        "项目": _item_value(event),
        "金额": float(amount),
        "时间": to_feishu_timestamp_ms(to_datetime(time_value)),
        "来源消息ID": msg.message_id,
        "来源序号": sequence,
    }
    payer = get_sender_payer(msg.sender_open_id)
    if payer:
        fields["支出方"] = payer
    category = normalize_category(event.category)
    if category:
        fields["分类"] = category
    return fields


async def write_bill_events(
    bitable,
    msg: ParsedIncomingMessage,
    events: list[BookkeepingEvent],
    received_at,
) -> BillWriteOutcome:
    """按来源消息ID+序号做幂等追加；查询失败时不写入，避免重复记账。"""
    if not events:
        return BillWriteOutcome(ok=True)
    if not getattr(bitable, "is_bookkeeping_configured", False):
        return BillWriteOutcome(
            ok=False,
            attempted=len(events),
            error="bookkeeping table not configured",
        )

    try:
        existing = await bitable.find_family_bill_source_sequences(msg.message_id)
    except Exception:
        logger.exception(
            "family bill source lookup failed; skip write: message_id=%s",
            msg.message_id,
        )
        return BillWriteOutcome(
            ok=False,
            attempted=len(events),
            error="source lookup failed",
        )

    outcome = BillWriteOutcome(ok=True, attempted=len(events))
    for sequence, event in enumerate(events, start=1):
        if sequence in existing:
            outcome.skipped += 1
            continue
        try:
            fields = build_bill_fields(msg, event, sequence, received_at)
            result = await bitable.append_family_bill_record(fields)
        except Exception:
            logger.exception(
                "family bill append raised: message_id=%s sequence=%s",
                msg.message_id,
                sequence,
            )
            outcome.ok = False
            outcome.error = "append failed"
            continue
        if result is not None and result.get("code") == 0:
            outcome.written += 1
        else:
            outcome.ok = False
            outcome.error = "append failed"
            logger.error(
                "family bill append failed: message_id=%s sequence=%s result=%s",
                msg.message_id,
                sequence,
                result,
            )
    if outcome.written + outcome.skipped != outcome.attempted:
        outcome.ok = False
    return outcome
