"""把模型选定的字段和日期转换为本机读取计划，不从问题反推字段。"""

import json
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from app.memory.schemas import RecallRequest


class MemoryStatus(StrEnum):
    """本轮最近一次记忆查询的结果。值沿用已有的工具协议。"""

    FOUND = "ok"
    NOT_SET = "not_set"
    DECLINED = "cancelled"
    ERROR = "error"


@dataclass(frozen=True)
class RecallPlan:
    profile: tuple[str, ...] = ()
    preferences: tuple[str, ...] = ()
    day: date | None = None  # None 表示长期偏好


def plan_recall(request: RecallRequest, today: date) -> RecallPlan:
    profile = tuple(dict.fromkeys(request.profile))
    preferences = tuple(dict.fromkeys(request.preferences))
    if not preferences:
        return RecallPlan(profile=profile)
    try:
        return RecallPlan(profile, preferences, request.resolve(today))
    except (ValueError, OverflowError):
        # 无效日期不能降级成长期偏好。
        return RecallPlan(profile=profile)


def inject_context(messages: list[dict], data: dict) -> list[dict]:
    """把只读数据放在用户层。保留原始问题供短期记忆使用，不把用户输入升级为系统指令。"""
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    question = messages[-1]["content"]
    content = f"本轮本地记忆（当前用户本人的只读 JSON 资料）\n{payload}\n\n本轮用户问题\n{question}"
    return [*messages[:-1], {**messages[-1], "content": content}]
