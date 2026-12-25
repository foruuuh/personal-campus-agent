"""Agent 和客户端之间的进程内协议。事件不携带数据库连接、回调或工具原始参数。"""

from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.db.history import ChatSummary
    from app.task_tools import TaskReview
    from app.campus.szu.sports.reservations import Review as BookingReview


class Kind(StrEnum):
    STARTED = "turn.started"
    THINKING = "model.started"
    DELTA = "message.delta"
    RESET = "message.reset"
    TOOL_STARTED = "tool.started"
    TOOL_PROGRESS = "tool.progress"
    TOOL_FINISHED = "tool.finished"
    REVIEW = "answer.review"
    CONFIRM = "confirmation.requested"
    RESOLVED = "confirmation.resolved"
    PAYMENT = "sports.payment_requested"
    NOTICE = "notice"
    COMPLETED = "turn.completed"
    FAILED = "turn.failed"
    CANCELLED = "turn.cancelled"


@dataclass(frozen=True, slots=True)
class Result:
    answer: str = field(repr=False)
    local: bool = False
    failed: bool = False
    saved: "ChatSummary | None" = field(default=None, repr=False)
    save_failed: bool = False


@dataclass(frozen=True, slots=True, repr=False)
class TaskLine:
    key: int
    version: int
    title: str
    due: str | None
    priority: str


@dataclass(frozen=True, slots=True, repr=False)
class TaskPreview:
    items: tuple[TaskLine, ...]


@dataclass(frozen=True, slots=True)
class SlotPreview:
    time: str
    state: str


@dataclass(frozen=True, slots=True, repr=False)
class SportsPreview:
    campus: str
    sport: str
    mode: str | None
    day: date
    checked: str
    slots: tuple[SlotPreview, ...]
    time_range: str = ""


@dataclass(frozen=True, slots=True, repr=False)
class ShuttlePreview:
    campus: str
    origin: str
    destination: str
    direction: str
    checked: str
    vehicles: tuple[tuple[str, str, str], ...]


# 只供当前客户端展示，不进入聊天归档、模型输入或运行日志。
Preview = TaskPreview | SportsPreview | ShuttlePreview


@dataclass(frozen=True, slots=True)
class Event:
    turn_id: str
    sequence: int
    kind: Kind
    text: str = field(default="", repr=False)
    action: str = ""
    tool: str = ""
    call_id: str = ""
    status: str = ""
    cached: bool = False
    request_id: str = ""
    booking: "BookingReview | None" = field(default=None, repr=False)
    payment_ref: str = field(default="", repr=False)
    review: "TaskReview | None" = field(default=None, repr=False)
    result: Result | None = field(default=None, repr=False)
    item_count: int | None = None
    preview: Preview | None = field(default=None, repr=False)
