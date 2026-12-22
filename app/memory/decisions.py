"""按本机实际状态选择模型给出的分支。这里没有网络请求、用户授权或写入。"""

from dataclasses import dataclass, field
from datetime import time

from app.db.models import EducationLevel
from app.memory.schemas import FieldDecision, MemoryAction, MemoryField


@dataclass(frozen=True)
class ResolvedDecision:
    action: MemoryAction
    previous: object = field(repr=False)
    unchanged: bool = False


def resolve_decision(
    key: MemoryField, value: str | int, previous: object, plan: FieldDecision
) -> ResolvedDecision:
    """每个字段独立判断。休息 0 分钟是已设置的有效值。"""
    if key == "name" and previous == "我":
        previous = None  # 仅有偏好时创建的占位称呼。
    if isinstance(previous, time):
        previous = previous.strftime("%H:%M")
    if previous is None:
        return ResolvedDecision(plan.missing, None)
    # 研究生的笼统描述不能覆盖已知的硕士或博士阶段。
    if previous == value or (
        key == "education_level"
        and previous in (EducationLevel.MASTER, EducationLevel.PHD)
        and value == EducationLevel.GRADUATE
    ):
        return ResolvedDecision("IGNORE", previous, unchanged=True)
    return ResolvedDecision(plan.different, previous)
