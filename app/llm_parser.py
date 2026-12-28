"""调用 LLM 将自然语言解析为逐句的家务事件。"""

import json
import logging
import re

import httpx

from app.chore_taxonomy import (
    ACTIONS_BY_CODE,
    SUPPORTED_BUCKETS,
    SUPPORTED_TASK_CODES,
    format_prompt_catalog,
)
from app.config import settings
from app.schemas import ClarificationRequest, LLMParseResult, ParsedChoreTask

logger = logging.getLogger(__name__)

# 兼容已有调用方，返回计分展示大类；LLM 实际输出的是叶子 task_code。
DEFAULT_TASK_TYPES = list(SUPPORTED_BUCKETS)

_VALID_DECISIONS = {"accept", "clarify", "ignore", "unsupported"}
_VALID_ACTORS = {"self", "other", "unclear", "none"}
_VALID_COMPLETIONS = {
    "completed",
    "in_progress",
    "partial",
    "planned",
    "not_done",
    "question",
    "request",
    "reminder",
    "hypothetical",
    "chit_chat",
    "other",
    "none",
}
_VALID_POLARITIES = {"positive", "negative"}
_MAX_COUNT_PER_CODE = 3
_MAX_CANDIDATES = 4

SYSTEM_PROMPT = """你是家庭家务记录系统的语义解析器。你的职责是逐句判断并抽取「已完成的本人动作」，不是计分器。

## 固定范围
只接受同时满足以下条件的家务事件：
- actor=self：说话者本人完成；不能是其他家庭成员、别人或机器完成。
- completion=completed：明确已经做完；计划、疑问、提醒、请求、正在做、做了一半、还没做完都不算。
- polarity=positive：不是否定完成。
- 能明确映射到下面目录中的一个 task_code。

不满足时绝不进入 accept。

## 与家庭记账分开
- 购物、付款、发工资、报销、转账、消费记录属于记账，不属于家务完成；一律 ignore，不要映射成任何 task_code。
- 购买家务用品不等于已经完成家务，例如“买拖把30”不能映射成拖地，“买猫粮150”不能映射成喂猫。
- 混合句只抽取其中的家务部分，例如“我洗了碗，买菜花了35”只接受洗碗。

## 叶子动作目录（task_code 只能从这里选）
__TASK_CATALOG__

每个叶子动作单独计一项；同一叶子动作内的多个说法或对象重复描述，默认只算一项，只有用户明确说重复几次才用 count 累计。

## 输出格式
只输出 JSON，不要 markdown，不要解释。结构必须是：
{
  "clauses": [
    {
      "quote": "用户原文中的连续片段",
      "actor": "self",
      "completion": "completed",
      "polarity": "positive",
      "decision": "accept",
      "task_code": "wash_dishes",
      "count": 1,
      "confidence": 0.95,
      "reason": "explicit_completed"
    }
  ]
}

字段约束：
- quote：必须是输入原文中逐字出现的连续片段，不要改写。
- actor：self / other / unclear / none。
- completion：completed / in_progress / partial / planned / not_done / question / request / reminder / hypothetical / chit_chat / other / none。
- polarity：positive / negative。
- decision：
  - accept：本人明确完成、映射明确的叶子动作；必须给出合法 task_code 和 count。
  - clarify：已完成家务但动作或对象不明确，需要问用户；给 0~4 个最可能的候选 task_code，不要同时 accept。
  - ignore：非家务、非本人、未完成、否定、疑问、计划、提醒、模糊到无法列候选等情况。
  - unsupported：确实是已完成家务，但已明确不属于目录中的支持动作。
- task_code：仅 accept/clarify 的候选需要；其他情况可为空字符串。
- candidates：仅 clarify 使用，填 0~4 个候选 task_code 的数组；其他情况可为空数组。
- count：仅 accept 使用，表示相同叶子动作的明确次数，默认 1；不要因为换了对象就重复计数。
- confidence：0~1，仅作参考。
- reason：简短原因码，例如 explicit_completed、other_actor、planned、in_progress、partial、question、reminder、negative、ambiguous_action、unsupported_chore、non_chore。

一条消息有多个事件时输出多个 clauses，每个事件单独一个对象。相同事件不要重复输出。

## 判定优先级
1. 不是家务、闲聊、抱怨、提问、提醒、计划、请求、假设 → ignore，绝不 accept。
2. 其他家庭成员、别人或机器完成 → ignore（other_actor），绝不 accept；不要因为句中有“我”就改判本人。
   如果说话者本人明确在帮忙（如“我帮妈妈洗了碗”），执行者仍是本人，可判 self。
3. 本人但正在做、做了一半、还没做完、尚未开始 → ignore（in_progress / partial / not_done），暂不计分。
4. 本人明确完成，但只有“收拾好了”“打扫了一下”“弄好了”等泛化表达 → clarify，并列出候选；不要强行归类。
5. 本人明确完成且对象、动作明确 → accept；不同 task_code 分别输出；同一 task_code 只有明确重复才增加 count。
6. 确实是家务但不在目录范围（如买菜、取快递、遛狗）→ unsupported，不映射到任何支持动作。

## 分类边界
- “擦桌子、擦灶台、台面擦了” → wipe_surface；这些属于同一叶子，默认只计 1 项。
- “擦桌子又刷马桶” → wipe_surface + brush_toilet，两项分别计分。
- “铲猫砂、换水、添粮” → scoop_litter / refill_pet_water / feed_pet 分别计分；都属于虎妞照护大类。
- “洗床单、洗被套” → wash_bedding；“换床单、换被套” → change_bedding；不要归到 wash_clothes 或 tidy_room。
- “整理房间” → tidy_room；“整理柜子/抽屉/物品归位” → organize_items；“整理床铺/叠被子” → make_bed；“叠衣服” → fold_clothes。
- “备菜、准备食材” → cook_meal，与做饭属于同一叶子，不额外再加一项。
- “洗好的衣服挂起来了” → 只认 hang_clothes，不要推断之前洗过衣服。
- “扫了地又拖了地” → sweep_floor + mop_floor；“清理厨房又拖地” → clean_kitchen + mop_floor。
- “我妈洗了碗” → 不是本人，ignore；“碗洗了吗” → question；“地还没拖” → not_done。
- “我洗了碗，地明天再拖” → 只 accept wash_dishes；拖地 ignore。
- “我洗了碗但没洗干净” → 动作已完成，仍可 accept wash_dishes；否定修饰的是干净程度，不是是否做完。
- “我擦了桌子，又擦了一遍桌子” → 同一叶子 wipe_surface，count=2。
- “我做了午饭和晚饭” → 同一叶子 cook_meal 的两次明确完成，count=2；“我做了两个菜”是一次做饭，count=1。

## 裸任务名
__BARE_TASK_RULE__
如果用户只发了一个任务名或别称，且当前允许裸任务名，视为本人已完成，actor=self、completion=completed、decision=accept、count=1。
如果不允许裸任务名，应 decision=clarify，并给出对应的候选 task_code，询问是否刚完成。

## 输出前自检
- 是否每个 accept 都满足 self + completed + positive + 合法 task_code？
- 是否把不同叶子动作正确拆开了，同时没有把同一叶子动作的多个对象重复计分？
- quote 是否原样出现在输入中？
- 无法判断时是否选择 clarify，而不是猜测 accept？
"""


def _extract_json(text: str) -> str:
    text = text.strip()
    if "```" in text:
        text = re.sub(r"^.*?```(?:json)?\s*", "", text, flags=re.DOTALL)
        text = re.sub(r"\s*```.*$", "", text, flags=re.DOTALL)
    return text.strip()


def _normalized_quote(text: str) -> str:
    return re.sub(r"\s+", "", text).strip("“”\"'「」")


def _coerce_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_confidence(value) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _make_task(code: str, quote: str, confidence: float) -> ParsedChoreTask:
    action = ACTIONS_BY_CODE[code]
    return ParsedChoreTask(
        task_type=action.bucket,
        task_code=code,
        confidence=confidence,
        evidence=quote,
    )


def _parse_clauses(
    data: dict,
    valid_codes: set[str],
    source_text: str,
) -> LLMParseResult:
    """校验模型输出，并由确定性代码聚合叶子动作及次数。"""
    clauses = data.get("clauses")
    if not isinstance(clauses, list):
        raise ValueError("LLM response missing clauses list")

    normalized_source = _normalized_quote(source_text)
    accepted: dict[str, dict] = {}
    ignored: list[str] = []
    clarifications: list[ClarificationRequest] = []

    for index, clause in enumerate(clauses):
        if not isinstance(clause, dict):
            raise ValueError(f"clause {index} is not an object")

        quote = str(clause.get("quote", "")).strip()
        decision = str(clause.get("decision", "")).strip()
        actor = str(clause.get("actor", "")).strip()
        completion = str(clause.get("completion", "")).strip()
        polarity = str(clause.get("polarity", "")).strip()
        reason = str(clause.get("reason", "")).strip() or "unspecified"
        confidence = _coerce_confidence(clause.get("confidence", 0.0))

        if decision not in _VALID_DECISIONS:
            raise ValueError(f"invalid decision {decision!r}")
        if actor not in _VALID_ACTORS:
            raise ValueError(f"invalid actor {actor!r}")
        if completion not in _VALID_COMPLETIONS:
            raise ValueError(f"invalid completion {completion!r}")
        if polarity not in _VALID_POLARITIES:
            raise ValueError(f"invalid polarity {polarity!r}")
        if not quote:
            raise ValueError(f"clause {index} has empty quote")
        if normalized_source and _normalized_quote(quote) not in normalized_source:
            raise ValueError(f"clause {index} quote is not in source text: {quote!r}")

        if decision == "accept":
            task_code = str(clause.get("task_code", "")).strip()
            if task_code not in valid_codes:
                raise ValueError(f"invalid accept task_code {task_code!r}")

            # 范围与完成度约束由代码再次把关，不单靠模型遵守。
            if actor != "self" or polarity != "positive" or completion != "completed":
                ignored.append(f"{quote}：{reason}")
                continue

            count = max(1, min(_MAX_COUNT_PER_CODE, _coerce_int(clause.get("count", 1), 1)))
            if task_code in accepted:
                # 同一叶子在同一消息里即使被模型拆成多个 clause，
                # 也不能把“擦了桌子、擦了灶台”重复计分。显式次数由 count 表达。
                accepted[task_code]["count"] = max(
                    accepted[task_code]["count"],
                    count,
                )
                accepted[task_code]["confidence"] = max(
                    accepted[task_code]["confidence"], confidence
                )
            else:
                accepted[task_code] = {
                    "count": count,
                    "confidence": confidence,
                    "quote": quote,
                }

        elif decision == "clarify":
            # 模型已判断这条需要先向用户确认（动作不明，或群聊只报了裸任务名）。
            # clarify 本身不计分，直接把问题问出去；不要再用 accept 的
            # actor/completion 条件二次过滤，否则裸任务名的 clarify 会被降级为
            # ignored，用户只会看到“这条没有计分”。
            raw_candidates = clause.get("candidates", [])
            if not isinstance(raw_candidates, list):
                raise ValueError(f"clause {index} candidates is not a list")
            candidate_codes: list[str] = []
            for raw_code in raw_candidates:
                code = str(raw_code).strip()
                if code in valid_codes and code not in candidate_codes:
                    candidate_codes.append(code)
            candidate_codes = candidate_codes[:_MAX_CANDIDATES]
            clarifications.append(
                ClarificationRequest(
                    quote=quote,
                    candidates=[_make_task(code, quote, confidence) for code in candidate_codes],
                    reason=reason,
                )
            )

        elif decision in {"ignore", "unsupported"}:
            ignored.append(f"{quote}：{reason}")

    tasks: list[ParsedChoreTask] = []
    for code, info in accepted.items():
        for _ in range(info["count"]):
            tasks.append(_make_task(code, info["quote"], info["confidence"]))

    return LLMParseResult(
        tasks=tasks,
        ignored=ignored,
        need_confirm=bool(clarifications),
        clarifications=clarifications,
    )


class LLMParser:
    def __init__(self) -> None:
        self._api_key = settings.llm_api_key
        self._base_url = settings.llm_base_url.rstrip("/")
        self._model = settings.llm_model
        self._client = httpx.AsyncClient(timeout=30.0)

    async def parse_chore_text(
        self,
        text: str,
        task_codes: list[str] | None = None,
        *,
        allow_bare_task: bool = True,
    ) -> LLMParseResult:
        if not self._api_key:
            logger.error("LLM_API_KEY not configured")
            return LLMParseResult(
                need_confirm=True, raw_response="LLM_API_KEY not configured", failed=True
            )

        requested_codes = set(task_codes or SUPPORTED_TASK_CODES)
        valid_codes = requested_codes & set(SUPPORTED_TASK_CODES)
        if not valid_codes:
            valid_codes = set(SUPPORTED_TASK_CODES)

        bare_rule = (
            "当前允许裸任务名（私聊记录场景）。"
            if allow_bare_task
            else "当前不允许裸任务名（群聊中缺少完成语境）。"
        )
        system_prompt = SYSTEM_PROMPT.replace("__TASK_CATALOG__", format_prompt_catalog()).replace(
            "__BARE_TASK_RULE__", bare_rule
        )
        user_prompt = f"请解析以下家务描述：{text}"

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
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.1,
                },
            )
            resp.raise_for_status()
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
        except Exception as e:
            logger.error("LLM API call failed: %s", e)
            return LLMParseResult(need_confirm=True, raw_response=str(e), failed=True)

        return self._parse_response(content, valid_codes, text)

    def _parse_response(
        self,
        content: str,
        valid_codes: set[str] | None = None,
        source_text: str = "",
    ) -> LLMParseResult:
        raw = content
        try:
            json_str = _extract_json(content)
            data = json.loads(json_str)
            if not isinstance(data, dict):
                raise ValueError("LLM response is not a JSON object")
            result = _parse_clauses(
                data,
                valid_codes or set(SUPPORTED_TASK_CODES),
                source_text,
            )
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            logger.error("LLM structured response invalid: %s, raw=%s", e, content)
            return LLMParseResult(
                need_confirm=True,
                raw_response=raw,
                failed=True,
            )
        result.raw_response = raw
        return result


llm_parser = LLMParser()
