"""家庭记账的短期待补充状态。"""

from dataclasses import dataclass
import time

from app.chore_service import normalize_chore_input_text
from app.config import settings
from app.schemas import BookkeepingEvent, ParsedIncomingMessage

_CANCEL_WORDS = {
    "取消",
    "算了",
    "不用了",
    "不用",
    "不记了",
    "别记了",
    "不记",
    "撤销",
    "放弃",
}


@dataclass
class PendingBookkeeping:
    original_message_id: str
    text: str
    events: list[BookkeepingEvent]
    created_at: float
    expires_at: float


_pending: dict[tuple[str, str], PendingBookkeeping] = {}


def _key(msg: ParsedIncomingMessage) -> tuple[str, str]:
    return msg.chat_id, msg.sender_open_id


def set_bookkeeping_pending(
    msg: ParsedIncomingMessage,
    text: str,
    events: list[BookkeepingEvent],
) -> None:
    now = time.time()
    _pending[_key(msg)] = PendingBookkeeping(
        original_message_id=msg.message_id,
        text=text,
        events=list(events),
        created_at=now,
        expires_at=now + max(1, settings.clarification_ttl_seconds),
    )


def refresh_bookkeeping_pending(
    msg: ParsedIncomingMessage,
    pending: PendingBookkeeping,
    text: str,
    events: list[BookkeepingEvent],
) -> None:
    now = time.time()
    _pending[_key(msg)] = PendingBookkeeping(
        original_message_id=pending.original_message_id,
        text=text,
        events=list(events),
        created_at=now,
        expires_at=now + max(1, settings.clarification_ttl_seconds),
    )


def get_bookkeeping_pending(
    msg: ParsedIncomingMessage,
) -> PendingBookkeeping | None:
    pending = _pending.get(_key(msg))
    if pending and time.time() >= pending.expires_at:
        _pending.pop(_key(msg), None)
        return None
    return pending


def clear_bookkeeping_pending(msg: ParsedIncomingMessage) -> None:
    _pending.pop(_key(msg), None)


def clear_all_bookkeeping_pending() -> None:
    _pending.clear()


def is_cancel_reply(text: str) -> bool:
    cleaned = normalize_chore_input_text(text).strip(" 。.!！~～")
    return cleaned in _CANCEL_WORDS


def combine_supplement(pending: PendingBookkeeping, reply: str) -> str:
    return f"{pending.text}\n用户补充：{reply}"
