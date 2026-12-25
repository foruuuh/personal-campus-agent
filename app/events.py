"""Agent 和客户端之间的进程内协议。事件不携带数据库连接、回调或工具原始参数。"""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.db.history import ChatSummary
    from app.task_tools import TaskReview


class Kind(StrEnum):
    STARTED = "turn.started"
    THINKING = "model.started"
    DELTA = "message.delta"
    RESET = "message.reset"
    TOOL_STARTED = "tool.started"
    TOOL_FINISHED = "tool.finished"
    REVIEW = "answer.review"
    CONFIRM = "confirmation.requested"
    RESOLVED = "confirmation.resolved"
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
    review: "TaskReview | None" = field(default=None, repr=False)
    result: Result | None = field(default=None, repr=False)
