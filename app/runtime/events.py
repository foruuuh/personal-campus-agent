"""Agent 和客户端之间的进程内协议。事件不携带数据库连接、回调或工具原始参数。"""

from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from app.campus.identity import CampusSystem
    from app.campus.szu.sports.reservations import Review as BookingReview
    from app.db.history import ChatSummary
    from app.tools.tasks import TaskReview


class Kind(StrEnum):
    STARTED = "turn.started"
    THINKING = "model.started"
    TOOL_CATALOG = "model.external_tools"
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
    PARTIAL = "turn.partial"
    FAILED = "turn.failed"
    CANCELLED = "turn.cancelled"


class RunStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    UNVERIFIED = "unverified"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Receipt:
    operation_id: str
    tool: str
    status: str
    text: str = field(repr=False)
    committed: bool


@dataclass(frozen=True, slots=True)
class Result:
    answer: str = field(repr=False)
    local: bool = False
    failed: bool = False
    saved: "ChatSummary | None" = field(default=None, repr=False)
    save_failed: bool = False
    status: RunStatus = RunStatus.SUCCEEDED
    receipts: tuple[Receipt, ...] = field(default=(), repr=False)
    body: str | None = field(default=None, repr=False)
    access: tuple["CampusSystem", ...] = ()
    resume_query: bool = False
    presentation: "Presentation | None" = field(default=None, repr=False)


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
    quote: str = ""
    minutes_to_start: int | None = None


@dataclass(frozen=True, slots=True, repr=False)
class SportsPreview:
    campus: str
    sport: str
    mode: str | None
    day: date
    checked: str
    slots: tuple[SlotPreview, ...]
    time_range: str = ""
    availability: str = "unchecked"
    message: str = ""
    dates: tuple[date, ...] = ()


@dataclass(frozen=True, slots=True, repr=False)
class ShuttlePreview:
    campus: str
    origin: str
    destination: str
    direction: str
    checked: str
    vehicles: tuple[tuple[str, str, str], ...]


# 只供当前客户端展示，不进入聊天归档、模型输入或运行日志。
@dataclass(frozen=True, slots=True, repr=False)
class GuidePreview:
    """本次查询与本轮新增来源，仅用于实时界面。最终引用由回答核验确定。"""

    candidate: str
    topic: str = ""
    codes: tuple[str, ...] = ()
    new_codes: tuple[str, ...] = ()
    aspects: tuple[str, ...] = ()


Preview = TaskPreview | SportsPreview | ShuttlePreview | GuidePreview


type BlockKind = Literal["compare", "slots", "dates", "tasks", "shuttle"]


@dataclass(frozen=True, slots=True, repr=False)
class DisplayBlock:
    """模型只做选择，传给客户端的是与本轮执行记录绑定的只读快照。"""

    kind: BlockKind
    previews: tuple[SportsPreview | TaskPreview | ShuttlePreview, ...]
    selected_time: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class Presentation:
    """空 blocks 表示只展示正文。操作确认与回执走独立通道。"""

    blocks: tuple[DisplayBlock, ...] = ()
    followups: tuple[str, ...] = ()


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
    can_stop: bool = False
    operation_id: str = ""
