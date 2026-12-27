"""家庭记账的分类、支出方映射和提示词目录。"""

from app.chore_service import get_member_name


# 与飞书「家庭账单」的「分类」单选字段选项保持完全一致。
BILL_CATEGORIES: tuple[str, ...] = (
    "吃（外食和外卖）",
    "吃",
    "生活支出",
    "shopping",
    "LB",
    "大件产品/其他",
    "休闲消费",
    "宠物",
    "获🉐️收入",
)

CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "吃": "购买食材、生鲜和居家做饭用食品，例如盒马买菜、菜市场买菜、超市购买食材",
    "吃（外食和外卖）": "餐厅堂食、外食、美团和其他外卖点餐",
    "生活支出": "日用品、交通、通讯、水电燃气等日常生活开销",
    "shopping": "服饰、数码、家居等日常购物",
    "LB": "含义未明确；只有原文明确出现 LB 时才使用，否则留空",
    "大件产品/其他": "大件商品，或无法归入其他分类的支出",
    "休闲消费": "娱乐、旅游、休闲等消费",
    "宠物": "宠物食品、用品、医疗、洗护等支出",
    "获🉐️收入": "工资、奖金、报销、退款到账、收款等收入",
}

# 家务积分里的成员缩写与家庭账单「支出方」选项的对应关系。
_PAYER_ALIASES: dict[str, str] = {
    "lb": "绿宝",
    "hb": "何宝",
    "绿宝": "绿宝",
    "何宝": "何宝",
}


def normalize_category(value) -> str | None:
    if not isinstance(value, str):
        return None
    category = value.strip()
    return category if category in BILL_CATEGORIES else None


def normalize_payer(value) -> str | None:
    if not isinstance(value, str):
        return None
    return _PAYER_ALIASES.get(value.strip().casefold())


def get_sender_payer(sender_open_id: str) -> str | None:
    """复用家务积分的成员映射，再转换成家庭账单的支出方选项。"""
    return normalize_payer(get_member_name(sender_open_id))


def format_category_catalog() -> str:
    return "\n".join(
        f"- `{category}`：{CATEGORY_DESCRIPTIONS[category]}" for category in BILL_CATEGORIES
    )
