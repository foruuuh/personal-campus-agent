"""待办工具入参与客户端审核对象。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from app.db.tasks import (
    Priority,
    Status,
    TaskDraft,
)
from app.runtime.working_memory import (
    PausedTasks,
    QueryReference,
    TaskFilters,
)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Query(TaskFilters, QueryReference):
    # 新模型请求显式描述查询目的，旧工具调用和离线回放仍可省略。
    model_config = ConfigDict(json_schema_extra={"required": ["purpose"]})

    purpose: Literal["read", "locate", "delete", "update"] = Field(
        default="read",
        description="填写用户最终目标。先看清单、等用户回复再删也填 delete，准备修改填 update，"
        "单纯查看或分析用 read。仅定位用 locate，优先直接用变更工具。",
    )


class Lookup(Input):
    task_id: int = Field(gt=0, le=2**63 - 1)


class Source(Lookup):
    version: int = Field(gt=0, le=2**63 - 1, description="本轮已查询的版本号")


class NewTodo(Input):
    title: str = Field(
        min_length=1, max_length=100, description="简明的单项待办标题，不含日期和优先级"
    )
    due: str | None = Field(
        default=None,
        description="YYYY-MM-DD、明天、周五等，可加 HH:MM。仅日期为全天，没说日期留空，勿猜具体时间。",
    )
    priority: Priority = Field(
        default="medium", description="高 high、中 medium、低 low。未指定时用 medium。"
    )


class TaskWrite(Input):
    # 兼容旧调用方。工具不再向模型索取引文，任务来源由本机归档关联。
    evidence: SkipJsonSchema[str | None] = Field(default=None, exclude=True)


class TaskProposal(TaskWrite):
    tasks: list[NewTodo] = Field(
        min_length=1, max_length=20, description="按用户提及顺序一次列出所有要新建的待办"
    )
    topic: str | None = Field(default=None, max_length=40, description="仅在用户指定已有专题时填写")


@dataclass(frozen=True)
class TaskReview:
    drafts: tuple[TaskDraft, ...]
    topic: str | None
    existing: frozenset[str]
    paused: PausedTasks | None = None


type ReviewTasks = Callable[[TaskReview], tuple[TaskDraft, ...] | PausedTasks | None]


class TaskTarget(Input):
    target_title: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="优先逐字使用用户提到的完整原任务标题，勿缩短成多项共有的词",
    )
    task_id: int | None = Field(
        default=None,
        gt=0,
        le=2**63 - 1,
        description="仅在已知真实任务编号时填写，列表序号用 position",
    )
    position: int | None = Field(
        default=None, ge=1, description="仅用户说了序号时用，从 1 开始。点名时用 target_title"
    )
    recent: bool = Field(
        default=False,
        description="仅用代词指向刚改的那一项时用 true。若用户说了名称则用 target_title",
    )
    topic: str | None = Field(default=None, max_length=40, description="用户指定的已有专题名称")


class DeleteTasks(Input):
    targets: Annotated[list[TaskTarget], Field(min_length=1)] | Literal["overdue", "shown"] = Field(
        description="按逾期条件删除传 overdue。承接刚才展示的整组传 shown，仅限原对象。"
        "指定个别任务则传数组，逐项给标题、序号或已知编号。",
    )
    overdue_days: int | None = Field(
        default=None,
        ge=1,
        description="仅配合 overdue。逾期 N 天传 N，按本地日历精确匹配。全部逾期省略。条数不填这里。",
    )


class Change(TaskWrite, TaskTarget):
    title: str | None = Field(
        default=None, min_length=1, max_length=100, description="新建或改名后的标题"
    )
    due: str | None = Field(
        default=None,
        description="YYYY-MM-DD、周五、下周一等，可加空格和 HH:MM。不猜时间，清除用空字符串",
    )
    status: Status | None = None
    priority: Priority | None = None
    progress: str | None = Field(
        default=None, max_length=300, description="简短的已知进展，不含私下讨论和原话"
    )
    dependency: str | None = Field(
        default=None, max_length=160, description="明确的前置事项或阻塞条件"
    )
