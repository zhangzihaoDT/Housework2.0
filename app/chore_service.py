"""家务积分业务逻辑"""

import json
import re
import logging

from app.config import settings
from app.chore_taxonomy import (
    ACTIONS_BY_CODE,
    SUPPORTED_BUCKETS,
    SUPPORTED_TASK_CODES,
    get_task_label,
)
from app.schemas import ParsedChoreTask
from app.time_utils import get_date_fields as _get_date_fields

logger = logging.getLogger(__name__)

CHORE_PREFIXES = ("家务：", "家务:")

TASK_POINTS: dict[str, int] = {
    "做饭": 1,
    "洗碗": 1,
    "扫地": 1,
    "拖地": 1,
    "倒垃圾": 1,
    "洗衣服": 1,
    "晾衣服": 1,
    "收衣服": 1,
    "整理收纳": 1,
    "叠衣铺床": 1,
    "换洗床品": 1,
    "清洁打扫": 1,
    "虎妞照护": 1,
}

_member_map: dict[str, str] | None = None


def get_member_map() -> dict[str, str]:
    global _member_map
    if _member_map is not None:
        return _member_map
    raw = settings.member_map_json
    if not raw:
        _member_map = {}
        return _member_map
    try:
        _member_map = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as e:
        logger.warning("failed to parse MEMBER_MAP_JSON: %s", e)
        _member_map = {}
    return _member_map


def get_member_name(sender_id: str) -> str:
    mapping = get_member_map()
    if sender_id in mapping:
        return mapping[sender_id]
    if len(sender_id) > 12:
        return sender_id[:4] + "..." + sender_id[-4:]
    return sender_id


def get_date_fields(ts: int | None = None) -> dict[str, str]:
    return _get_date_fields(ts)


def get_default_task_types() -> list[str]:
    return list(SUPPORTED_BUCKETS)


def get_default_task_codes() -> list[str]:
    return list(SUPPORTED_TASK_CODES)


def get_task_points(task_type: str) -> int:
    return TASK_POINTS.get(task_type, 0)


def calculate_total_points(tasks: list[ParsedChoreTask]) -> int:
    total = 0
    for task in tasks:
        if ACTIONS_BY_CODE.get(task.task_code):
            total += 1
        else:
            total += get_task_points(task.task_type)
    return total


SUPPORTED_TASKS_TEXT = "当前支持：做饭、洗碗、扫地、拖地、倒垃圾、洗衣服、晾衣服、收衣服、整理收纳、叠衣铺床、换洗床品、清洁打扫、虎妞照护。"


def format_supported_tasks_reply() -> str:
    return SUPPORTED_TASKS_TEXT


def format_chore_reply(tasks: list[ParsedChoreTask], total_points: int) -> str:
    lines = [f"已记录 {len(tasks)} 项家务，共 {total_points} 分："]
    for t in tasks:
        pts = 1 if ACTIONS_BY_CODE.get(t.task_code) else get_task_points(t.task_type)
        label = get_task_label(t) or t.task_type
        if label != t.task_type:
            lines.append(f"- {label}（{t.task_type}）：{pts} 分")
        else:
            lines.append(f"- {label}：{pts} 分")
    return "\n".join(lines)


def normalize_chore_input_text(text: str) -> str:
    text = text.strip()
    if text.startswith("@"):
        text = re.sub(r"^@\S+\s*", "", text).strip()
    return text


def is_chore_message(text: str) -> bool:
    return bool(extract_chore_text(text))


def extract_chore_text(text: str) -> str:
    normalized = normalize_chore_input_text(text)
    if not normalized:
        return ""
    for prefix in CHORE_PREFIXES:
        if normalized.startswith(prefix):
            return normalized[len(prefix):].strip()
    return normalized
