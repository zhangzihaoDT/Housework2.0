"""im.message.receive_v1 事件处理核心逻辑"""

import asyncio
import json
import logging

from app.bitable_client import bitable_client
from app.bookkeeping_clarification import (
    clear_bookkeeping_pending,
    combine_supplement,
    get_bookkeeping_pending,
    is_cancel_reply,
    refresh_bookkeeping_pending,
    set_bookkeeping_pending,
)
from app.bookkeeping_parser import bookkeeping_parser
from app.bookkeeping_rules import (
    looks_like_bookkeeping,
    missing_question,
    split_events,
)
from app.bookkeeping_service import format_write_reply, write_bill_events
from app.chore_rules import match_chores
from app.chore_service import (
    calculate_total_points,
    extract_chore_text,
    format_chore_reply,
    format_supported_tasks_reply,
    get_default_task_codes,
    get_member_name,
    normalize_chore_input_text,
)
from app.clarification_service import (
    clear_pending,
    consume_first_request,
    format_clarification,
    get_pending,
    interpret_pending_reply,
    set_pending,
)
from app.config import settings
from app.feishu_client import feishu_client
from app.llm_parser import llm_parser
from app.query_service import (
    classify_intent,
    handle_period_score,
    handle_recent_chores,
    handle_recent_summary,
)
from app.schemas import (
    BookkeepingEvent,
    BookkeepingParseResult,
    FeishuMessageEvent,
    LLMParseResult,
    ParsedIncomingMessage,
)
from app.settlement_period import compute_period_id
from app.time_utils import now_local

logger = logging.getLogger(__name__)

_processed_message_ids: set[str] = set()


def _dedup(message_id: str) -> bool:
    if message_id in _processed_message_ids:
        return True
    _processed_message_ids.add(message_id)
    if len(_processed_message_ids) > 10000:
        _processed_message_ids.clear()
    return False


def _get_current_period_id() -> str:
    anchor = settings.settlement_anchor_date
    if anchor:
        return compute_period_id(anchor, settings.settlement_interval_days)
    return ""


def _ignored_reply(ignored: list[str]) -> str:
    joined = "\n".join(ignored)
    if "other_actor" in joined:
        return "只记录你本人已经完成的家务，这条未计分。"
    incomplete_markers = (
        "in_progress",
        "partial",
        "not_done",
        "planned",
        "question",
        "request",
        "reminder",
        "hypothetical",
        "negative",
    )
    if any(marker in joined for marker in incomplete_markers):
        return "这条没有明确表示你本人已经完成，暂不计分。"
    if "unsupported" in joined:
        return "这类家务暂不在计分范围内。"
    if "ambiguous" in joined:
        return "我还不确定具体是哪项家务，请再说清楚一点。"
    return f"这条没有计分。{format_supported_tasks_reply()}"


def _build_chore_reply(result: LLMParseResult) -> str:
    if result.tasks:
        reply = format_chore_reply(result.tasks, calculate_total_points(result.tasks))
    elif result.clarifications:
        reply = format_clarification(result.clarifications[0], len(result.clarifications))
    elif result.failed:
        reply = "解析服务暂时不可用，这条家务暂未计分，请稍后重新发送。"
    elif result.ignored:
        reply = _ignored_reply(result.ignored)
    else:
        reply = "这条没有计分。"

    if result.tasks and result.clarifications:
        reply += "\n\n" + format_clarification(result.clarifications[0], len(result.clarifications))
    if result.tasks and result.ignored:
        reply += "\n\n其余内容未计入家务积分。"
    return reply


def _serialize_ai_result(
    chore_result: LLMParseResult | None,
    bookkeeping_result: BookkeepingParseResult | None,
) -> str:
    if chore_result is not None and bookkeeping_result is not None:
        payload = {
            "chore": chore_result.model_dump(mode="json"),
            "bookkeeping": bookkeeping_result.model_dump(mode="json"),
        }
    elif bookkeeping_result is not None:
        payload = bookkeeping_result.model_dump(mode="json")
    elif chore_result is not None:
        payload = chore_result.model_dump(mode="json")
    else:
        payload = {}
    return json.dumps(payload, ensure_ascii=False)


async def _record_and_reply(
    msg: ParsedIncomingMessage,
    *,
    raw_text: str,
    normalized_text: str,
    chore_text: str,
    status: str,
    base_reply: str,
    capability: str = "chore",
    chore_result: LLMParseResult | None = None,
    bookkeeping_result: BookkeepingParseResult | None = None,
    bill_write_events: list[BookkeepingEvent] | None = None,
) -> str:
    """写原始输入、可选的业务记录并回复；家务与记账共用。"""
    tasks = chore_result.tasks if chore_result else []
    total_points = calculate_total_points(tasks) if tasks else 0
    task_count = len(tasks)
    now = now_local()
    received_at = int(now.timestamp())
    period_id = _get_current_period_id()

    raw_input_ok = True
    if bitable_client.is_configured:
        try:
            ri_res = await bitable_client.append_raw_input(
                message_id=msg.message_id,
                chat_id=msg.chat_id,
                sender_id=msg.sender_open_id,
                raw_text=raw_text,
                normalized_text=normalized_text,
                chore_text=chore_text,
                status=status,
                received_at=received_at,
                ai_result_json=_serialize_ai_result(chore_result, bookkeeping_result),
                total_points=total_points,
                task_count=task_count,
                reply_text=base_reply,
                capability=capability,
            )
            raw_input_ok = ri_res is not None and ri_res.get("code") == 0
        except Exception:
            raw_input_ok = False
            logger.exception("raw_inputs write failed: message_id=%s", msg.message_id)

    chore_records_ok = True
    if bitable_client.is_configured and tasks:
        try:
            cr_results = await bitable_client.append_chore_records(
                message_id=msg.message_id,
                chat_id=msg.chat_id,
                sender_id=msg.sender_open_id,
                tasks=tasks,
                source_text=chore_text,
                member_name=get_member_name(msg.sender_open_id),
                date=received_at,
                period_id=period_id,
            )
            chore_records_ok = all(
                item is not None and item.get("code") == 0 for item in cr_results
            )
        except Exception:
            chore_records_ok = False
            logger.exception("chore_records write failed: message_id=%s", msg.message_id)

    bill_events = bill_write_events or []
    bill_outcome = None
    if bill_events:
        bill_outcome = await write_bill_events(bitable_client, msg, bill_events, received_at)

    reply_text = base_reply
    if tasks and not (raw_input_ok and chore_records_ok):
        reply_text = reply_text.replace("已记录", "已识别", 1)
        reply_text = reply_text.replace("：", "，但写入多维表格失败，请稍后检查：", 1)
    if bill_events and bill_outcome is not None and not bill_outcome.ok:
        reply_text = reply_text.replace("已记账", "已识别账单", 1)
        reply_text += "\n\n家庭账单写入失败，请稍后重试。"

    result_api = await feishu_client.send_text_message(
        msg.receive_id_type, msg.receive_id, reply_text
    )
    if result_api.get("code") == 0:
        logger.info("replied to message: message_id=%s", msg.message_id)
    else:
        logger.error(
            "failed to reply to message: message_id=%s result=%s",
            msg.message_id,
            result_api,
        )
    return reply_text


def _active_pending_kind(chore_pending, bookkeeping_pending) -> str | None:
    if chore_pending and bookkeeping_pending:
        return (
            "chore" if chore_pending.created_at >= bookkeeping_pending.created_at else "bookkeeping"
        )
    if chore_pending:
        return "chore"
    if bookkeeping_pending:
        return "bookkeeping"
    return None


def _question_for_remaining_pending(msg: ParsedIncomingMessage, cleared: str) -> str:
    if cleared != "chore":
        chore_pending = get_pending(msg)
        if chore_pending:
            return format_clarification(chore_pending.requests[0], len(chore_pending.requests))
    if cleared != "bookkeeping":
        bookkeeping_pending = get_bookkeeping_pending(msg)
        if bookkeeping_pending:
            return missing_question(bookkeeping_pending.events)
    return ""


async def _handle_pending_turns(msg: ParsedIncomingMessage) -> str | None:
    """处理该发送者已有待确认问题；返回 None 表示按新消息继续解析。"""
    while True:
        chore_pending = get_pending(msg)
        bookkeeping_pending = get_bookkeeping_pending(msg)
        kind = _active_pending_kind(chore_pending, bookkeeping_pending)
        if kind is None:
            return None

        if kind == "chore":
            decision = interpret_pending_reply(msg.raw_text, chore_pending)
            if decision.kind == "cancel":
                clear_pending(msg)
                reply = "好的，这条不记。"
                other = _question_for_remaining_pending(msg, "chore")
                if other:
                    reply += "\n\n" + other
                result = LLMParseResult(
                    ignored=["用户取消待确认"],
                    raw_response="clarification_cancelled",
                )
                return await _record_and_reply(
                    msg,
                    raw_text=msg.raw_text,
                    normalized_text=normalize_chore_input_text(msg.raw_text),
                    chore_text=normalize_chore_input_text(msg.raw_text),
                    status="ignored",
                    chore_result=result,
                    base_reply=reply,
                )

            if decision.kind in {"choose", "need_detail"}:
                request = chore_pending.requests[0]
                reply = format_clarification(request, len(chore_pending.requests))
                result = LLMParseResult(
                    need_confirm=True,
                    clarifications=chore_pending.requests,
                    raw_response="clarification_choice_required",
                )
                return await _record_and_reply(
                    msg,
                    raw_text=msg.raw_text,
                    normalized_text=normalize_chore_input_text(msg.raw_text),
                    chore_text=normalize_chore_input_text(msg.raw_text),
                    status="need_confirm",
                    chore_result=result,
                    base_reply=reply,
                )

            if decision.kind == "confirm" and decision.candidate is not None:
                candidate = decision.candidate.model_copy(deep=True)
                original_text = chore_pending.original_text
                consume_first_request(msg, chore_pending)
                remaining_pending = get_pending(msg)
                remaining = remaining_pending.requests if remaining_pending else []
                result = LLMParseResult(
                    tasks=[candidate],
                    need_confirm=bool(remaining),
                    clarifications=remaining,
                    raw_response="clarification_confirmed",
                )
                reply = format_chore_reply([candidate], calculate_total_points([candidate]))
                if remaining:
                    reply += "\n\n" + format_clarification(remaining[0], len(remaining))
                else:
                    other = _question_for_remaining_pending(msg, "chore")
                    if other:
                        reply += "\n\n" + other
                return await _record_and_reply(
                    msg,
                    raw_text=msg.raw_text,
                    normalized_text=normalize_chore_input_text(msg.raw_text),
                    chore_text=original_text,
                    status="parsed",
                    chore_result=result,
                    base_reply=reply,
                )

            if decision.kind == "new_message":
                clear_pending(msg)
                continue

        else:
            if is_cancel_reply(msg.raw_text):
                clear_bookkeeping_pending(msg)
                reply = "好的，不记这笔账。"
                other = _question_for_remaining_pending(msg, "bookkeeping")
                if other:
                    reply += "\n\n" + other
                event = BookkeepingEvent(
                    quote=msg.raw_text,
                    decision="ignore",
                    reason="cancelled",
                )
                result = BookkeepingParseResult(
                    events=[event],
                    raw_response="bookkeeping_cancelled",
                )
                return await _record_and_reply(
                    msg,
                    raw_text=msg.raw_text,
                    normalized_text=normalize_chore_input_text(msg.raw_text),
                    chore_text="",
                    status="ignored",
                    capability="bookkeeping",
                    bookkeeping_result=result,
                    base_reply=reply,
                )

            combined_text = combine_supplement(bookkeeping_pending, msg.raw_text)
            book_result = await bookkeeping_parser.parse_bookkeeping_text(combined_text)
            if book_result.failed:
                return await _record_and_reply(
                    msg,
                    raw_text=msg.raw_text,
                    normalized_text=normalize_chore_input_text(msg.raw_text),
                    chore_text="",
                    status="failed",
                    capability="bookkeeping",
                    bookkeeping_result=book_result,
                    base_reply=(
                        "记账解析暂时不可用，这条暂未记账。请稍后重试，或回复「取消」放弃这笔记账。"
                    ),
                )

            writes, clarifications = split_events(book_result)
            if clarifications:
                refresh_bookkeeping_pending(msg, bookkeeping_pending, combined_text, clarifications)
                return await _record_and_reply(
                    msg,
                    raw_text=msg.raw_text,
                    normalized_text=normalize_chore_input_text(msg.raw_text),
                    chore_text="",
                    status="need_confirm",
                    capability="bookkeeping",
                    bookkeeping_result=book_result,
                    base_reply=missing_question(clarifications),
                )

            if writes:
                clear_bookkeeping_pending(msg)
                reply = format_write_reply(writes)
                other = _question_for_remaining_pending(msg, "bookkeeping")
                if other:
                    reply += "\n\n" + other
                return await _record_and_reply(
                    msg,
                    raw_text=msg.raw_text,
                    normalized_text=normalize_chore_input_text(msg.raw_text),
                    chore_text="",
                    status="parsed",
                    capability="bookkeeping",
                    bookkeeping_result=book_result,
                    bill_write_events=writes,
                    base_reply=reply,
                )

            # 补充内容仍未被识别为记账：清理待补充状态，按新的普通消息继续。
            clear_bookkeeping_pending(msg)
            continue


async def _parse_chore_result(msg: ParsedIncomingMessage, chore_text: str) -> LLMParseResult:
    logger.info(
        "calling LLM to parse chore: message_id=%s chore_text=%s",
        msg.message_id,
        chore_text,
    )
    result = await llm_parser.parse_chore_text(
        chore_text,
        get_default_task_codes(),
        allow_bare_task=msg.receive_id_type == "open_id",
    )
    if result.failed and settings.rule_fallback_enabled:
        fallback_tasks = match_chores(chore_text)
        if fallback_tasks:
            logger.info(
                "LLM unavailable, rule fallback matched: message_id=%s tasks=%s",
                msg.message_id,
                [task.task_code or task.task_type for task in fallback_tasks],
            )
            result = LLMParseResult(
                tasks=fallback_tasks,
                need_confirm=False,
                raw_response="rule fallback",
            )
        else:
            logger.warning(
                "LLM unavailable and rule fallback matched nothing: message_id=%s",
                msg.message_id,
            )
    return result


async def _handle_query_intent(msg: ParsedIncomingMessage) -> str | None:
    if not settings.query_enabled:
        return None
    try:
        intent = classify_intent(msg.raw_text)
    except Exception:
        logger.exception("intent classification failed: message_id=%s", msg.message_id)
        intent = {"type": "chore_log"}

    try:
        if intent["type"] == "recent_chores":
            return await handle_recent_chores(msg, int(intent.get("days", 5)))
        if intent["type"] == "recent_summary":
            return await handle_recent_summary(msg, int(intent.get("days", 3)))
        if intent["type"] == "period_score":
            return await handle_period_score(msg, str(intent.get("period", "current")))
    except Exception:
        logger.exception("query handling failed: message_id=%s", msg.message_id)
        error_text = "查询失败，请稍后再试。"
        await feishu_client.send_text_message(msg.receive_id_type, msg.receive_id, error_text)
        return error_text
    return None


async def _handle_billing_chore_message(
    msg: ParsedIncomingMessage,
    raw_text: str,
    normalized: str,
    chore_text: str,
) -> str:
    should_try_bookkeeping = (
        settings.bookkeeping_enabled
        and bool(settings.feishu_table_family_bills)
        and bitable_client.is_bookkeeping_configured
        and looks_like_bookkeeping(chore_text)
    )

    if should_try_bookkeeping:
        chore_result, book_result = await asyncio.gather(
            _parse_chore_result(msg, chore_text),
            bookkeeping_parser.parse_bookkeeping_text(chore_text),
        )
    else:
        chore_result = await _parse_chore_result(msg, chore_text)
        book_result = None

    if book_result is not None and book_result.failed:
        logger.warning(
            "bookkeeping parse failed: message_id=%s raw=%s",
            msg.message_id,
            book_result.raw_response,
        )

    bill_writes: list[BookkeepingEvent] = []
    bill_clarifications: list[BookkeepingEvent] = []
    if book_result is not None and not book_result.failed:
        bill_writes, bill_clarifications = split_events(book_result)

    # 同一消息有部分账单需要补充时，整批账单先不写，避免补充后重复。
    effective_bill_writes = [] if bill_clarifications else bill_writes

    if bill_clarifications:
        # 先设账单，再设家务；两个时间戳接近时让家务问题先被问到。
        set_bookkeeping_pending(msg, chore_text, bill_clarifications)
    if chore_result.clarifications:
        set_pending(msg, chore_result.clarifications, chore_text)

    parts: list[str] = []
    if chore_result.tasks or chore_result.clarifications:
        parts.append(_build_chore_reply(chore_result))
    elif (
        not bill_clarifications
        and not effective_bill_writes
        and not (book_result is not None and book_result.failed)
    ):
        parts.append(_build_chore_reply(chore_result))

    if bill_clarifications and not chore_result.clarifications:
        parts.append(missing_question(bill_clarifications))
    elif effective_bill_writes:
        parts.append(format_write_reply(effective_bill_writes))
    if book_result is not None and book_result.failed:
        parts.append("记账解析暂时不可用，这条未记账，请稍后重试。")
    if chore_result.clarifications and bill_clarifications:
        parts.append("另外还有一笔账单信息待补充，完成上面的确认后我会继续问你。")

    if not parts:
        parts.append("这条没有计分。")
    reply = "\n\n".join(parts)

    has_write = bool(chore_result.tasks or effective_bill_writes)
    has_clarification = bool(chore_result.clarifications or bill_clarifications)
    has_failure = bool(chore_result.failed or (book_result is not None and book_result.failed))
    if has_write:
        status = "parsed"
    elif has_clarification:
        status = "need_confirm"
    elif has_failure:
        status = "failed"
    else:
        status = "ignored"

    chore_action = bool(chore_result.tasks or chore_result.clarifications or chore_result.failed)
    booking_action = bool(
        effective_bill_writes
        or bill_clarifications
        or (book_result is not None and book_result.failed)
    )
    if chore_action and booking_action:
        capability = "both"
    elif booking_action:
        capability = "bookkeeping"
    else:
        capability = "chore"

    if chore_result.tasks or chore_result.clarifications or chore_result.failed:
        chore_text_for_raw = chore_text
    else:
        chore_text_for_raw = ""

    return await _record_and_reply(
        msg,
        raw_text=raw_text,
        normalized_text=normalized,
        chore_text=chore_text_for_raw,
        status=status,
        capability=capability,
        chore_result=chore_result,
        bookkeeping_result=book_result,
        bill_write_events=effective_bill_writes,
        base_reply=reply,
    )


async def handle_incoming_message(msg: ParsedIncomingMessage) -> str | None:
    """统一入站入口：待确认交互 → 查询 → 家务/记账并行分支。"""
    if _dedup(msg.message_id):
        logger.info("ignored duplicate message_id=%s", msg.message_id)
        return None

    pending_reply = await _handle_pending_turns(msg)
    if pending_reply is not None:
        return pending_reply

    query_reply = await _handle_query_intent(msg)
    if query_reply is not None:
        return query_reply

    raw_text = msg.raw_text
    normalized = normalize_chore_input_text(raw_text)
    chore_text = extract_chore_text(raw_text)

    logger.info(
        "message check: message_id=%s raw_text=%s normalized=%s chore_text=%s",
        msg.message_id,
        raw_text,
        normalized,
        chore_text,
    )
    if not chore_text:
        logger.info("ignored empty message: message_id=%s", msg.message_id)
        return None

    if bitable_client.is_configured:
        try:
            already_exists = await bitable_client.find_raw_input_by_message_id(msg.message_id)
            if already_exists:
                logger.info(
                    "persistent dedup: skipped duplicate message_id=%s",
                    msg.message_id,
                )
                return None
        except Exception:
            logger.warning(
                "persistent dedup check failed, proceeding: message_id=%s",
                msg.message_id,
            )

    return await _handle_billing_chore_message(msg, raw_text, normalized, chore_text)


async def handle_chore_message(msg: ParsedIncomingMessage) -> str | None:
    """兼容旧调用名；实际入口同时处理家务和记账两个分支。"""
    return await handle_incoming_message(msg)


async def handle_feishu_message_event(event_payload: dict) -> dict:
    header = event_payload.get("header", {})
    event = event_payload.get("event", {})
    event_type = header.get("event_type", "")

    logger.info("received event: event_type=%s", event_type)

    if event_type != "im.message.receive_v1":
        logger.info("ignored event: event_type=%s (not im.message.receive_v1)", event_type)
        return {
            "event_type": event_type,
            "handled": False,
            "reason": "not im.message.receive_v1",
        }

    msg_event = FeishuMessageEvent(**event)
    message = msg_event.message
    sender_open_id = msg_event.sender.sender_id.get("open_id", "")

    logger.info(
        "im.message.receive_v1: message_id=%s chat_id=%s chat_type=%s sender_open_id=%s message_type=%s",
        message.message_id,
        message.chat_id,
        message.chat_type,
        sender_open_id,
        message.message_type,
    )

    if message.message_type != "text":
        logger.info("ignored non-text message: message_type=%s", message.message_type)
        return {"handled": False, "reason": "non-text message"}

    try:
        content = json.loads(message.content)
        raw_text = content.get("text", "")
    except (json.JSONDecodeError, KeyError):
        logger.warning("failed to parse message content: %s", message.content)
        return {"handled": False, "reason": "parse content failed"}

    logger.info(
        "text message: message_id=%s chat_id=%s sender=%s raw_text=%s",
        message.message_id,
        message.chat_id,
        sender_open_id,
        raw_text,
    )

    chat_type = message.chat_type
    msg = ParsedIncomingMessage(
        message_id=message.message_id,
        chat_id=message.chat_id,
        sender_open_id=sender_open_id,
        raw_text=raw_text,
        receive_id_type="chat_id" if chat_type == "group" else "open_id",
        receive_id=message.chat_id if chat_type == "group" else sender_open_id,
    )

    reply_text = await handle_incoming_message(msg)
    return {"handled": True, "replied": reply_text is not None}
