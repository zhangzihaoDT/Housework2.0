"""调用 LLM 将自然语言解析为家庭账单事件草稿。"""

import json
import logging
import re
from datetime import date
from decimal import Decimal, InvalidOperation

import httpx

from app.bookkeeping_taxonomy import (
    format_category_catalog,
    normalize_category,
)
from app.config import settings
from app.schemas import BookkeepingEvent, BookkeepingParseResult
from app.time_utils import now_local

logger = logging.getLogger(__name__)

_VALID_DECISIONS = {"write", "clarify", "ignore"}
_VALID_ACTORS = {"self", "other", "unclear", "none"}
_VALID_COMPLETIONS = {
    "completed",
    "planned",
    "question",
    "request",
    "reminder",
    "hypothetical",
    "other",
    "none",
}
_VALID_DIRECTIONS = {"expense", "income", "unknown"}
_VALID_MISSING = {"amount", "direction", "actor"}
_VALID_REASONS = {
    "explicit_expense",
    "explicit_income",
    "missing_amount",
    "missing_direction",
    "missing_amount_direction",
    "ambiguous_actor",
    "not_bookkeeping",
    "other_actor",
    "planned",
    "question",
    "cancelled",
    "unspecified",
}

BOOKKEEPING_SYSTEM_PROMPT = """你是家庭记账系统的语义解析器。你的职责是抽取说话者本人已经发生的收支记录，不是计算器，也不是闲聊助手。

今天是 __TODAY__。只能依据用户原文判断，不能编造未说出的金额、方向、日期或分类。

## 范围
只处理「已经发生」且属于「说话者本人」的记账行为：
- 支出：买了东西、付了钱、消费、付款、下单、垫付等。
- 收入：工资、奖金、报销到账、退款到账、收款、别人转给说话者等。
- 记账式短句如「午饭32」「盒马买菜126」可视为已发生，按普通记账处理。
- 其他家庭成员、别人或机器支付且不是本人代垫的，不计账。
- 计划、疑问、提醒、假设、单纯抱怨、非财务行为都不计账。
- 如果明确是在问价、说计划、说别人，不要误当成记账。
- 「我洗了碗」「我拖了地」是家务不是记账，decision=ignore。
- 「买拖把30」是购物记账，不是完成拖地家务。
- 「昨天」解析为相对今天的日期；没有明确日期时 occurred_date 为 null，由代码使用消息时间。

## 分类目录（category 只能取以下原文，或者 null）
__CATEGORY_CATALOG__

分类规则：
- 居家食材采购（盒马买菜、菜市场、超市食材等）一定是「吃」。
- 餐厅堂食、外食、美团/外卖点餐一定是「吃（外食和外卖）」。
- 分类不清楚、可能是多个分类、或没有把握时一律 null，不要猜。
- 工资、报销、退款到账等收入通常为「获🉐️收入」；不确定时也填 null。
- category 不允许使用目录之外的值，也不允许创造同义分类。

## 拆分与输出
一条消息含多笔交易时拆成多个 events。相同交易不要重复输出。
必须只返回 JSON，结构如下：
{
  "events": [
    {
      "quote": "用户原文中的连续片段",
      "actor": "self",
      "completion": "completed",
      "decision": "write",
      "direction": "expense",
      "amount": "32.00",
      "item": "午饭外卖",
      "category": "吃（外食和外卖）",
      "occurred_date": null,
      "missing": [],
      "reason": "explicit_expense",
      "confidence": 0.95
    }
  ]
}

字段约束：
- quote：必须逐字出现在输入原文中的连续片段。
- actor：self / other / unclear / none。
- completion：completed / planned / question / request / reminder / hypothetical / other / none。
- decision：
  - write：本人、已完成，且金额和收支方向都明确。
  - clarify：可能是在记账，但缺少金额、收支方向或不能确定是否本人。
  - ignore：不是记账、别人完成、计划、疑问、提醒、虚构或纯粹闲聊。
- direction：expense（支出） / income（收入） / unknown。
- amount：正数字符串，不带货币符号、不含负号；没有明确金额时用 null。例如 "32.00"，不能编造。
- item：简短项目描述，如「午饭外卖」「盒马买菜」「工资」；没有可填 null。
- occurred_date：有明确日期或相对日期时为 YYYY-MM-DD；否则 null。不能把 null 当今天。
- missing：仅 clarify 使用，取值为 amount / direction / actor 的数组。
- reason：explicit_expense / explicit_income / missing_amount / missing_direction /
  missing_amount_direction / ambiguous_actor / not_bookkeeping / other_actor /
  planned / question / unspecified 之一，不确定用 unspecified。
- confidence：0~1。

## 判定优先级
1. 非记账、别人的钱、计划、疑问、提醒、假设 → ignore。
2. 说话者本人已完成，但金额不清 → clarify，missing 含 amount。
3. 金额明确，但「转了500」这种无法判断收支方向 → clarify，missing 含 direction。
4. 金额和方向都明确 → write，即使分类/item 不清楚也可以 write，分类用 null。
5. 如果是本人明确借出/垫付且能确定付款方向，可以记为支出。

## 例子
- 「盒马买菜126.5」→ write，expense，amount="126.5"，item="盒马买菜"，category="吃"
- 「在菜市场买菜花了38」→ write，expense，38，category="吃"
- 「美团外卖32」→ write，expense，32，category="吃（外食和外卖）"
- 「中午在餐厅吃饭120」→ write，expense，120，category="吃（外食和外卖）"
- 「买猫粮150」→ write，expense，150，category="宠物"
- 「发工资8000」→ write，income，8000，item="工资"，category="获🉐️收入"
- 「收到报销500」→ write，income，500，category="获🉐️收入"
- 「昨天打车28」→ write，expense，28，occurred_date=昨天（相对今天）
- 「我洗了碗」→ ignore；「买拖把30」→ write，expense，30，category 可为「生活支出」或 null
- 「我想买电脑5000」→ ignore；「这个多少钱」→ ignore；「我妈花了50」→ ignore
- 「昨天买菜花了点钱」→ clarify，missing=["amount"]
- 「转了500」→ clarify，missing=["direction"]
- 「我转给房东2000」→ write，expense，2000
- 「同事转给我100」→ write，income，100

不要输出 `收支`、`流水`、`月份` 等公式字段，也不要计算账户余额。"""


def _extract_json(text: str) -> str:
    text = text.strip()
    if "```" in text:
        text = re.sub(r"^.*?```(?:json)?\s*", "", text, flags=re.DOTALL)
        text = re.sub(r"\s*```.*$", "", text, flags=re.DOTALL)
    return text.strip()


def _normalized_source(text: str) -> str:
    return re.sub(r"\s+", "", text).strip("“”\"'「」")


def _normalize_amount(value) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip().replace(",", "").replace("，", "")
    raw = raw.removeprefix("¥").removeprefix("￥").strip()
    raw = raw.removesuffix("元").removesuffix("块").strip()
    if not re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return None
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    return format(amount, "f")


def _clean_item(value) -> str | None:
    if not isinstance(value, str):
        return None
    item = value.strip()
    if not item:
        return None
    return item[:200]


def _parse_date(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        date.fromisoformat(value.strip())
    except ValueError:
        return None
    return value.strip()


def _normalize_data_events(
    events: list[dict],
    source_text: str,
) -> list[BookkeepingEvent]:
    if not isinstance(events, list):
        raise ValueError("bookkeeping response missing events list")

    normalized_source = _normalized_source(source_text)
    normalized_events: list[BookkeepingEvent] = []

    for index, raw in enumerate(events):
        if not isinstance(raw, dict):
            raise ValueError(f"bookkeeping event {index} is not an object")

        quote = str(raw.get("quote", "")).strip()
        if not quote or _normalized_source(quote) not in normalized_source:
            raise ValueError(f"bookkeeping event {index} has invalid quote")

        actor = str(raw.get("actor", "none")).strip()
        completion = str(raw.get("completion", "none")).strip()
        decision = str(raw.get("decision", "ignore")).strip()
        direction = str(raw.get("direction", "unknown")).strip()
        reason = str(raw.get("reason", "unspecified")).strip()

        if actor not in _VALID_ACTORS:
            raise ValueError(f"invalid bookkeeping actor {actor!r}")
        if completion not in _VALID_COMPLETIONS:
            raise ValueError(f"invalid bookkeeping completion {completion!r}")
        if decision not in _VALID_DECISIONS:
            raise ValueError(f"invalid bookkeeping decision {decision!r}")
        if direction not in _VALID_DIRECTIONS:
            raise ValueError(f"invalid bookkeeping direction {direction!r}")
        if reason not in _VALID_REASONS:
            reason = "unspecified"

        amount = _normalize_amount(raw.get("amount"))
        item = _clean_item(raw.get("item"))
        category = normalize_category(raw.get("category"))
        occurred_date = _parse_date(raw.get("occurred_date"))
        try:
            confidence = max(0.0, min(1.0, float(raw.get("confidence", 0.0))))
        except (TypeError, ValueError):
            confidence = 0.0

        raw_missing = raw.get("missing", [])
        missing: list[str] = []
        if isinstance(raw_missing, list):
            missing = list(
                dict.fromkeys(
                    value
                    for value in raw_missing
                    if isinstance(value, str) and value in _VALID_MISSING
                )
            )

        if decision in {"write", "clarify"} and actor != "self":
            decision = "clarify" if actor == "unclear" else "ignore"
            if decision == "clarify":
                if "actor" not in missing:
                    missing.append("actor")
                reason = "ambiguous_actor"
            else:
                reason = "other_actor"

        if decision in {"write", "clarify"} and completion != "completed":
            decision = "ignore"
            reason = (
                completion
                if completion in {"planned", "question", "request", "reminder", "hypothetical"}
                else "not_bookkeeping"
            )
            missing = []

        if decision == "write":
            missing = []
            if amount is None:
                missing.append("amount")
            if direction == "unknown":
                missing.append("direction")
            if missing:
                decision = "clarify"
                reason = (
                    "missing_amount_direction"
                    if {"amount", "direction"} <= set(missing)
                    else "missing_amount"
                    if "amount" in missing
                    else "missing_direction"
                )
        elif decision == "clarify":
            computed: list[str] = []
            if "actor" in missing:
                computed.append("actor")
            if amount is None:
                computed.append("amount")
            if direction == "unknown":
                computed.append("direction")
            missing = computed
            if not missing:
                decision = "ignore"
                reason = "not_bookkeeping"
        elif decision == "ignore":
            missing = []

        normalized_events.append(
            BookkeepingEvent(
                quote=quote,
                actor=actor,
                completion=completion,
                decision=decision,
                direction=direction,
                amount=amount,
                item=item,
                category=category,
                occurred_date=occurred_date,
                missing=missing,
                reason=reason,
                confidence=confidence,
            )
        )

    return normalized_events


class BookkeepingParser:
    def __init__(self) -> None:
        self._api_key = settings.llm_api_key
        self._base_url = settings.llm_base_url.rstrip("/")
        self._model = settings.llm_model
        self._client = httpx.AsyncClient(timeout=30.0)

    async def parse_bookkeeping_text(
        self, text: str, today: str | None = None
    ) -> BookkeepingParseResult:
        if not self._api_key:
            logger.error("LLM_API_KEY not configured")
            return BookkeepingParseResult(raw_response="LLM_API_KEY not configured", failed=True)

        today_value = today or now_local().date().isoformat()
        system_prompt = BOOKKEEPING_SYSTEM_PROMPT.replace("__TODAY__", today_value).replace(
            "__CATEGORY_CATALOG__", format_category_catalog()
        )
        try:
            resp = await self._client.post(
                f"{self._base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self._model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": f"请解析以下记账描述：{text}"},
                    ],
                    "temperature": 0.1,
                },
            )
            resp.raise_for_status()
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
        except Exception as e:
            logger.error("bookkeeping LLM API call failed: %s", e)
            return BookkeepingParseResult(raw_response=str(e), failed=True)

        return self._parse_response(content, text)

    def _parse_response(self, content: str, source_text: str = "") -> BookkeepingParseResult:
        try:
            data = json.loads(_extract_json(content))
            if not isinstance(data, dict):
                raise ValueError("bookkeeping response is not a JSON object")
            events = _normalize_data_events(data.get("events", []), source_text)
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            logger.error("bookkeeping structured response invalid: %s, raw=%s", e, content)
            return BookkeepingParseResult(raw_response=content, failed=True)
        return BookkeepingParseResult(events=events, raw_response=content)


bookkeeping_parser = BookkeepingParser()
