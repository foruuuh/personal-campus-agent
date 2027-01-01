"""桌面和终端共用的值对象、枚举和显示规则，不暴露 ORM 实例或会话工厂。"""

from dataclasses import dataclass
from datetime import datetime

from app.campus.szu import BoardError, InboxItem, NoticeDetail, SyncResult
from app.campus.szu.inbox import INTERVALS
from app.campus.szu.schemas import CATEGORIES as NOTICE_CATEGORIES
from app.campus.szu.shuttle.route import CAMPUSES, DIRECTIONS, ShuttleError
from app.campus.szu.shuttle.service import CHINA, HOME
from app.campus.szu.sports.reservations import (
    Decision as BookingDecision,
    PaymentPage,
    UNPAID,
    PAID,
    RULES,
    RULE_SECTIONS,
    RULE_SOURCE,
    ORDERS_URL,
)
from app.db.claims import SharePolicy, StaleClaim
from app.db.history import INDEPENDENT, MAIN, ChatScope
from app.db.models import EDUCATION_LABELS
from app.db.portrait import BASIS, CATEGORIES, SCENES, STYLES, display
from app.db.tasks import PRIORITY, STATUS, TaskConflict, TaskDraft, deadline, describe, title_key
from app.runtime.events import (
    DisplayBlock,
    Event,
    GuidePreview,
    Kind,
    Presentation,
    Receipt,
    Result,
    RunStatus,
    ShuttlePreview,
    SportsPreview,
    TaskPreview,
)
from app.knowledge.catalog import linked_guides
from app.mcp.tools import server_of
from app.memory.receipts import LABELS
from app.memory.store import CORE_LIMIT, Options
from app.tools.tasks import TaskReview
from app.runtime.view_snapshot import (
    TASK_COLUMNS,
    TASK_PREVIEW_LIMIT,
    ViewSnapshot,
    parse_markdown,
    table_rows,
)
from app.runtime.working_memory import PausedTasks, TaskEdit

__all__ = [
    "BookingDecision",
    "PaymentPage",
    "UNPAID",
    "PAID",
    "RULES",
    "RULE_SECTIONS",
    "RULE_SOURCE",
    "ORDERS_URL",
    "INDEPENDENT",
    "MAIN",
    "ChatScope",
    "TaskDraft",
    "TaskReview",
    "PausedTasks",
    "TaskEdit",
    "TASK_COLUMNS",
    "TASK_PREVIEW_LIMIT",
    "ViewSnapshot",
    "parse_markdown",
    "table_rows",
    "PRIORITY",
    "STATUS",
    "TaskConflict",
    "deadline",
    "describe",
    "title_key",
    "BASIS",
    "CATEGORIES",
    "SCENES",
    "STYLES",
    "display",
    "linked_guides",
    "server_of",
    "SharePolicy",
    "StaleClaim",
    "EDUCATION_LABELS",
    "CORE_LIMIT",
    "LABELS",
    "Options",
    "PortraitItem",
    "Evidence",
    "CAMPUSES",
    "DIRECTIONS",
    "ShuttleError",
    "CHINA",
    "HOME",
    "BoardError",
    "InboxItem",
    "NoticeDetail",
    "SyncResult",
    "INTERVALS",
    "InboxOptions",
    "Overview",
    "OverviewTask",
    "ReviewItem",
    "NOTICE_CATEGORIES",
    "TaskPreview",
    "Presentation",
    "DisplayBlock",
    "GuidePreview",
    "SportsPreview",
    "ShuttlePreview",
    "Event",
    "Kind",
    "Result",
    "RunStatus",
    "Receipt",
    "StorageError",
]


@dataclass(frozen=True, slots=True, repr=False)
class OverviewTask:
    key: int
    title: str
    when: str


@dataclass(frozen=True, slots=True, repr=False)
class Overview:
    name: str
    tasks: tuple[OverviewTask, ...]
    today_count: int
    tomorrow_count: int
    unread: int
    recommended: int


@dataclass(frozen=True, slots=True)
class InboxOptions:
    interval: int = 0
    personalized: bool = True
    desktop_alerts: bool = False
    last_sync: datetime | None = None
    remembered: bool = False
    llm_filter: bool = False


@dataclass(frozen=True, slots=True, repr=False)
class ReviewItem:
    id: str
    preview: str


class StorageError(RuntimeError):
    """本机存储失败，原始数据库异常不暴露给客户端。"""


@dataclass(frozen=True, slots=True)
class PortraitItem:
    id: str
    version: int
    category: str
    scene: str
    scope: int
    slot: str
    value: str
    basis: str
    local_only: bool
    core_version: int | None


@dataclass(frozen=True, slots=True)
class Evidence:
    interaction_id: str
    created_at: datetime
    origin: str
    turn_id: int | None
