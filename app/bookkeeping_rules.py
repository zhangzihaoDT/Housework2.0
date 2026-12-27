"""家庭记账分支的轻量候选判断和展示格式化。"""

import re

from app.bookkeeping_taxonomy import normalize_category
from app.chore_service import normalize_chore_input_text
from app.schemas import BookkeepingEvent

_MONEY_AMOUNT_RE = re.compile(
    r"(?:[¥￥]\s*\d+(?:\.\d+)?"
    r"|\d[\d,]*(?:\.\d+)?\s*(?:元|块|圆|毛|角)"
    r"|[零〇一二两三四五六七八九十百千万]+\s*(?:元|块|圆))"
)
_MEAL_AMOUNT_RE = re.compile(
    r"(?:早饭|早餐|午饭|午餐|晚饭|晚餐|吃饭|外卖|咖啡|奶茶|打车|买菜|盒马|菜市场)"
    r".{0,10}\d+(?:\.\d+)?"
    r"|\d+(?:\.\d+)?\s*(?:元|块).{0,10}"
    r"(?:早饭|早餐|午饭|午餐|晚饭|晚餐|吃饭|外卖|咖啡|奶茶|打车|买菜|盒马|菜市场)"
)
_TRANSFER_RE = re.compile(r"转(?:了|给|我|账|到)")
_BOOKKEEPING_WORDS = (
    "花了",
    "花费",
    "花掉",
    "付了",
    "付款",
    "支付",
    "付钱",
    "记账",
    "记一笔",
    "消费",
    "买单",
    "结账",
    "买了",
    "购买",
    "下单",
    "外卖",
    "餐厅",
    "盒马",
    "菜市场",
    "超市",
    "工资",
    "奖金",
    "报销",
    "到账",
    "入账",
    "退款",
    "收入",
    "支出",
    "收款",
    "转给",
    "转账",
    "转我",
    "房租",
    "水费",
    "电费",
    "燃气",
    "话费",
    "加油",
    "充值",
    "充了",
    "红包",
    "猫粮",
    "购物",
    "退货",
)


def format_event_summary(event: BookkeepingEvent) -> str:
    if event.item:
        return event.item[:40]
    if event.quote:
        return event.quote[:40]
    return "未命名账目"


def looks_like_bookkeeping(text: str) -> bool:
    """只负责判断是否值得调用记账解析器，最终分类仍由 LLM + 代码校验。"""
    normalized = normalize_chore_input_text(text)
    if not normalized:
        return False
    if (
        _MONEY_AMOUNT_RE.search(normalized)
        or _MEAL_AMOUNT_RE.search(normalized)
        or _TRANSFER_RE.search(normalized)
    ):
        return True
    return any(word in normalized for word in _BOOKKEEPING_WORDS)


def split_events(result) -> tuple[list[BookkeepingEvent], list[BookkeepingEvent]]:
    writes = [event for event in result.events if event.decision == "write"]
    clarifications = [event for event in result.events if event.decision == "clarify"]
    return writes, clarifications


def missing_question(events: list[BookkeepingEvent]) -> str:
    """为缺少金额、方向或归属的账目生成简洁的补充问题。"""
    lines = ["这笔记账还需要补充信息："]
    for index, event in enumerate(events, start=1):
        label = format_event_summary(event)
        missing = set(event.missing)
        asks: list[str] = []
        if "actor" in missing:
            asks.append("是不是你本人发生的？")
        if "amount" in missing:
            asks.append("具体金额是多少元？")
        if "direction" in missing:
            asks.append("这是支出还是收入？")
        if not asks:
            asks.append("请补充金额，或说明是支出还是收入。")
        lines.append(f"{index}. 「{label}」{' '.join(asks)}")
    lines.append("直接回复补充内容即可；回复「取消」可放弃这条记账。")
    return "\n".join(lines)


def category_or_unclassified(category: str | None) -> str:
    normalized = normalize_category(category)
    return normalized or "未分类"
