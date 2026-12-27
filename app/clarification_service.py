"""短期待确认状态：处理“确认 / 取消 / 选择候选”的互动回复。"""

from dataclasses import dataclass, replace
import re
import time

from app.chore_rules import match_chores
from app.chore_service import normalize_chore_input_text
from app.chore_taxonomy import get_task_label
from app.config import settings
from app.schemas import ClarificationRequest, ParsedChoreTask, ParsedIncomingMessage


@dataclass
class PendingClarification:
    original_message_id: str
    original_text: str
    requests: list[ClarificationRequest]
    created_at: float
    expires_at: float


@dataclass(frozen=True)
class PendingDecision:
    kind: str  # confirm / cancel / choose / need_detail / new_message
    candidate: ParsedChoreTask | None = None


_pending: dict[tuple[str, str], PendingClarification] = {}

_CONFIRM_WORDS = {
    "对",
    "对的",
    "对呀",
    "是",
    "是的",
    "嗯",
    "嗯嗯",
    "确认",
    "确认记账",
    "没错",
    "好",
    "好的",
    "可以",
    "记吧",
    "记账",
    "是我",
    "刚做完",
}
_CANCEL_WORDS = {
    "取消",
    "算了",
    "不用了",
    "不用",
    "不记了",
    "别记了",
    "否",
    "不是",
    "不对",
    "撤销",
    "不记",
}
_CN_INDEX = {"一": 1, "二": 2, "三": 3, "四": 4, "①": 1, "②": 2, "③": 3, "④": 4}


def _key(msg: ParsedIncomingMessage) -> tuple[str, str]:
    return msg.chat_id, msg.sender_open_id


def set_pending(
    msg: ParsedIncomingMessage,
    requests: list[ClarificationRequest],
    original_text: str,
) -> None:
    if not requests:
        return
    now = time.time()
    _pending[_key(msg)] = PendingClarification(
        original_message_id=msg.message_id,
        original_text=original_text,
        requests=list(requests),
        created_at=now,
        expires_at=now + max(1, settings.clarification_ttl_seconds),
    )


def get_pending(msg: ParsedIncomingMessage) -> PendingClarification | None:
    pending = _pending.get(_key(msg))
    if pending and time.time() >= pending.expires_at:
        _pending.pop(_key(msg), None)
        return None
    return pending


def clear_pending(msg: ParsedIncomingMessage) -> None:
    _pending.pop(_key(msg), None)


def clear_all_pending() -> None:
    _pending.clear()


def consume_first_request(msg: ParsedIncomingMessage, pending: PendingClarification) -> None:
    """确认成功后推进到下一条待澄清内容；没有剩余则清除。"""
    remaining = pending.requests[1:]
    if not remaining:
        clear_pending(msg)
        return
    now = time.time()
    _pending[_key(msg)] = replace(
        pending,
        requests=remaining,
        created_at=now,
        expires_at=now + max(1, settings.clarification_ttl_seconds),
    )


def _clean_reply(text: str) -> str:
    cleaned = normalize_chore_input_text(text)
    return re.sub(r"[\s。.!！~～，,]+", "", cleaned)


def _choice_index(cleaned: str, candidate_count: int) -> int | None:
    cn = _CN_INDEX.get(cleaned)
    if cn is not None and cn <= candidate_count:
        return cn - 1
    cn_match = re.fullmatch(r"(?:第|选)?([一二三四])(?:个|项|号)?", cleaned)
    if cn_match:
        cn = _CN_INDEX[cn_match.group(1)]
        if cn <= candidate_count:
            return cn - 1
        return None

    match = re.fullmatch(r"(?:选|第)?([1-9])(?:个|项|号)?", cleaned)
    if not match:
        return None
    index = int(match.group(1)) - 1
    if 0 <= index < candidate_count:
        return index
    return None


def interpret_pending_reply(
    text: str,
    pending: PendingClarification,
) -> PendingDecision:
    """根据上一条待确认问题解释用户回复，不调用 LLM。"""
    request = pending.requests[0]
    candidates = request.candidates
    cleaned = _clean_reply(text)

    if cleaned in _CANCEL_WORDS:
        return PendingDecision(kind="cancel")

    if cleaned in _CONFIRM_WORDS:
        if len(candidates) == 1:
            return PendingDecision(kind="confirm", candidate=candidates[0])
        if len(candidates) > 1:
            return PendingDecision(kind="choose")
        return PendingDecision(kind="need_detail")

    index = _choice_index(cleaned, len(candidates))
    if index is not None:
        return PendingDecision(kind="confirm", candidate=candidates[index])
    if (
        re.fullmatch(r"(?:选|第)?\d+(?:个|项|号)?", cleaned)
        or re.fullmatch(r"(?:选|第)?[一二三四五](?:个|项|号)?", cleaned)
        or cleaned in _CN_INDEX
    ):
        return PendingDecision(kind="choose")

    # 用户直接说了候选动作，也视为选择，例如上一条问“是洗碗还是拖地”，回复“洗碗”。
    matched = match_chores(cleaned)
    matched_codes = {task.task_code for task in matched if task.task_code}
    candidate_codes = {candidate.task_code for candidate in candidates if candidate.task_code}
    if len(matched_codes) == 1 and matched_codes <= candidate_codes:
        code = next(iter(matched_codes))
        for candidate in candidates:
            if candidate.task_code == code:
                return PendingDecision(kind="confirm", candidate=candidate)

    # 没有命中候选时，把这句当成新的普通消息继续解析。
    return PendingDecision(kind="new_message")


def format_clarification(request: ClarificationRequest, remaining_count: int = 1) -> str:
    candidates = request.candidates
    if not candidates:
        return "我还不能确定你具体做了什么家务，请补充动作和对象，例如「我洗了碗」。"
    if len(candidates) == 1:
        label = get_task_label(candidates[0])
        question = f"你是说刚完成了「{label}」吗？\n请回复「确认」记账，或回复「取消」不记。"
    else:
        lines = ["我还不能确定具体是哪项家务："]
        for index, candidate in enumerate(candidates, start=1):
            lines.append(f"{index}. {get_task_label(candidate)}")
        lines.append("请回复编号选择；如果都不是，请直接说明。")
        question = "\n".join(lines)
    if remaining_count > 1:
        question += f"\n\n另有 {remaining_count - 1} 项待确认，确认完这项后我会继续问你。"
    return question
