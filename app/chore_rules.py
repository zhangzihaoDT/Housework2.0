"""本地规则家务解析器（高精度兜底）。

只在 LLM 不可用时使用，优先保证“不乱计分”：
- 只识别明确命中的叶子动作；
- 排除疑问、提醒、计划、否定、他人完成和进行中的描述；
- 不同叶子动作分别计分，同一叶子动作只有显式重复才累计。
"""

import re

from app.chore_service import normalize_chore_input_text
from app.chore_taxonomy import ACTIONS_BY_CODE, CHORE_ACTIONS
from app.schemas import ParsedChoreTask

_MAX_REPEAT = 3

_SPLIT_RE = re.compile(r"[，,。；;！!、\s]+|还有|然后|接着|顺便|顺手|并且|而且|以及|和|也")

# 两个及以上：数字 + 次/遍
_REPEAT_NUM_RE = re.compile(r"(两|二|三|四|五|[2-5])\s*(次|遍)")
_CN_NUM = {"两": 2, "二": 2, "三": 3, "四": 4, "五": 5}

# 又/再 ... 一遍/一次（同一动作再次发生）
_REPEAT_AGAIN_RE = re.compile(r"(又|再)[^，,。；;！!、]*?(一遍|一次)")

# 提醒、计划、疑问、否定和未完成描述等，命中则整句不计分。
_NEGATIVE_MARKERS = (
    "该",
    "需要",
    "提醒",
    "记得",
    "别忘",
    "别",
    "不要",
    "不用",
    "等会",
    "等下",
    "待会",
    "一会",
    "马上",
    "稍后",
    "打算",
    "计划",
    "准备去",
    "想去",
    "想要",
    "想",
    "明天",
    "下次",
    "以后",
    "了吗",
    "了没",
    "没有",
    "还没",
    "没",
    "好乱",
    "好脏",
    "没做",
    "没弄",
    "正在",
    "做了一半",
    "做到一半",
    "没做完",
    "没弄完",
    "还在做",
    "刚开始",
    "吗",
    "？",
    "?",
    "谁",
    "哪",
    "几点",
    "为什么",
    "怎么",
    "是否",
    "有没有",
)

_OTHER_ACTOR_MARKERS = (
    "我妈",
    "妈妈",
    "我爸",
    "爸爸",
    "老公",
    "老婆",
    "爱人",
    "对象",
    "室友",
    "孩子",
    "儿子",
    "女儿",
    "家人",
    "阿姨",
    "保姆",
    "别人",
    "他们",
    "她们",
    "他洗",
    "她洗",
    "他拖",
    "她拖",
    "他做",
    "她做",
)

_MACHINE_SUBJECT_RE = re.compile(r"^(?:是)?(?:洗衣机|洗碗机|扫地机器人|拖地机器人|机器人|自动)")

# 去掉体貌助词与重复标记，容忍“擦了桌子”“拖了两次地”“又扫了一遍”。
_PARTICLE_RE = re.compile(r"[了过着完]")
_REPEAT_TOKEN_RE = re.compile(r"(两|二|三|四|五|[2-5])\s*(次|遍)|一遍|一次|又|再")


def _normalize_for_match(text: str) -> str:
    text = _PARTICLE_RE.sub("", text)
    text = _REPEAT_TOKEN_RE.sub("", text)
    return text


# 别名展开为 (normalized_alias, code)，按长度降序以优先匹配更具体的说法。
_ALIAS_INDEX: list[tuple[str, str]] = sorted(
    (
        (_normalize_for_match(alias), action.code)
        for action in CHORE_ACTIONS
        for alias in action.aliases
    ),
    key=lambda x: len(x[0]),
    reverse=True,
)


def _find_alias_matches(normalized: str) -> list[str]:
    """查找别名并优先保留更长、不重叠的匹配。"""
    spans: list[tuple[int, int, str]] = []
    for alias, code in _ALIAS_INDEX:
        start = normalized.find(alias)
        while start != -1:
            spans.append((start, start + len(alias), code))
            start = normalized.find(alias, start + 1)

    spans.sort(key=lambda item: (-(item[1] - item[0]), item[0]))
    occupied = [False] * len(normalized)
    selected: list[tuple[int, int, str]] = []
    for start, end, code in spans:
        if any(occupied[start:end]):
            continue
        selected.append((start, end, code))
        for i in range(start, end):
            occupied[i] = True

    selected.sort(key=lambda item: item[0])
    return list(dict.fromkeys(code for _, _, code in selected))


def _match_codes(clause: str, last_code: str | None = None) -> list[str]:
    normalized = _normalize_for_match(clause)
    codes = _find_alias_matches(normalized)

    in_pet_context = any(ACTIONS_BY_CODE[code].bucket == "虎妞照护" for code in codes) or bool(
        last_code and ACTIONS_BY_CODE[last_code].bucket == "虎妞照护"
    )
    if in_pet_context:
        if "换水" in normalized and "refill_pet_water" not in codes:
            codes.append("refill_pet_water")
        if "添粮" in normalized and "feed_pet" not in codes:
            codes.append("feed_pet")

    clothes_codes = {"wash_clothes", "hang_clothes", "collect_clothes"}
    in_clothes_context = any(code in clothes_codes for code in codes) or (
        last_code in clothes_codes
    )
    if in_clothes_context and "叠" in normalized and "fold_clothes" not in codes:
        codes.append("fold_clothes")

    return codes


def _repeat_count(clause: str) -> int:
    """返回该句的显式重复次数（>=1）。"""
    match = _REPEAT_NUM_RE.search(clause)
    if match:
        raw = match.group(1)
        return _CN_NUM.get(raw, int(raw) if raw.isdigit() else 1)
    if _REPEAT_AGAIN_RE.search(clause):
        return 2
    return 1


def _is_non_positive(clause: str) -> bool:
    if any(marker in clause for marker in _NEGATIVE_MARKERS):
        return True
    if any(marker in clause for marker in _OTHER_ACTOR_MARKERS):
        return True
    if _MACHINE_SUBJECT_RE.match(clause):
        return True
    return "他" in clause.replace("其他", "") or "她" in clause


def match_chores(text: str) -> list[ParsedChoreTask]:
    """将文本解析为叶子家务动作；无法确定时返回空列表。"""
    normalized = normalize_chore_input_text(text)
    if not normalized:
        return []

    clauses = [clause.strip() for clause in _SPLIT_RE.split(normalized) if clause.strip()]
    counts: dict[str, int] = {}
    last_code: str | None = None

    for clause in clauses:
        if _is_non_positive(clause):
            continue
        repeat = _repeat_count(clause)
        codes = _match_codes(clause, last_code)
        if not codes:
            # “扫了地，又扫了一遍”中的第二次省略了宾语。
            if repeat > 1 and last_code:
                counts[last_code] = max(counts.get(last_code, 1), repeat)
            continue
        for code in codes:
            counts[code] = max(counts.get(code, 1), repeat)
        last_code = codes[-1]

    results: list[ParsedChoreTask] = []
    for code, count in counts.items():
        action = ACTIONS_BY_CODE[code]
        capped = max(1, min(_MAX_REPEAT, count))
        for _ in range(capped):
            results.append(
                ParsedChoreTask(
                    task_type=action.bucket,
                    task_code=code,
                    confidence=0.8,
                    evidence=normalized,
                )
            )
    return results
