"""个人任务按账户、专题隔离。每次确认都新增版本，原文只能经单独授权读取。"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.claims import context_epoch
from app.db.history import ChatScope, topic_for_owner
from app.db.models import ChatBinding, ChatSession, ChatTurn, TaskRevision, TaskRow, Topic

Status = Literal["todo", "doing", "done", "cancelled"]
STATUS = {"todo": "待开始", "doing": "进行中", "done": "已完成", "cancelled": "已取消"}
OPEN = ("todo", "doing")


def deadline(value: str, today: date) -> str | None:
    """保持原有精度。周一为每周第一天，周五指本周五，不猜测具体时刻。"""
    if not value.strip():
        return None
    day, _, clock = value.strip().partition(" ")
    relative = {"今天": 0, "明天": 1, "后天": 2}
    weekday = re.fullmatch(r"(下|本|这)?周([一二三四五六日天])", day)
    if day in relative:
        result = today + timedelta(days=relative[day])
    elif weekday:
        offset = "一二三四五六日".index(weekday[2].replace("天", "日")) - today.weekday()
        result = today + timedelta(days=offset + (7 if weekday[1] == "下" else 0))
    else:
        result = date.fromisoformat(day)
        if result.isoformat() != day:
            raise ValueError("日期格式错误")
    if not clock:
        return result.isoformat()
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", clock):
        raise ValueError("时间格式错误")
    return f"{result} {time.fromisoformat(clock):%H:%M}"


class TaskDraft(BaseModel):
    """只有这些字段可以出现在变更预览和任务清单中。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True, strict=True)
    title: str = Field(min_length=1, max_length=100)
    status: Status = "todo"
    due: str | None = None
    progress: str = Field(default="", max_length=300)
    dependency: str = Field(default="", max_length=160)
    topic_id: int | None = None

    @field_validator("title", "progress", "dependency")
    @classmethod
    def printable(cls, value):
        if value and not value.isprintable():
            raise ValueError("请使用单行文字")
        return value

    @field_validator("due")
    @classmethod
    def validate_due(cls, value):
        if value and deadline(value, date.today()) != value:
            raise ValueError("请使用完整日期")
        return value or None


@dataclass(frozen=True)
class Task:
    id: int
    version: int
    data: TaskDraft
    topic: str | None
    created_at: datetime
    origin: str
    turn_id: int | None
    archived_at: datetime | None

    @property
    def active(self):
        return self.data.status in OPEN

    @property
    def recorded(self) -> str:
        return self.created_at.replace(tzinfo=UTC).astimezone().strftime("%Y-%m-%d %H:%M")

    def public(self):
        return {
            "id": self.id,
            "version": self.version,
            "topic": self.topic,
            "recorded": self.recorded,
            "origin": self.origin,
            **self.data.model_dump(exclude={"topic_id"}),
        }


def describe(data: TaskDraft, topic: str | None) -> str:
    return (
        f"「{topic or '主聊天'}」{data.title} · {STATUS[data.status]}\n"
        f"截止  {data.due or '未设置'}\n进展  {data.progress or '未记录'}\n"
        f"前置事项  {data.dependency or '无'}"
    )


def _snapshot(row: TaskRow, rev: TaskRevision, topic: str | None) -> Task:
    data = TaskDraft(
        title=rev.title,
        status=rev.status,
        due=rev.due,
        progress=rev.progress,
        dependency=rev.dependency,
        topic_id=row.topic_id,
    )
    return Task(
        row.id, rev.version, data, topic, rev.created_at, rev.origin, rev.turn_id, rev.archived_at
    )


class TaskConflict(ValueError):
    """预览失效或有同名待办。不能静默覆盖任何任务。"""


class TaskBoard:
    def __init__(self, sessions: sessionmaker[Session], owner: int, scope: ChatScope):
        if scope.independent:
            raise ValueError("独立对话没有任务访问权限")
        self.sessions = sessions
        self.owner = owner
        self.scope = scope

    def _accessible(self, stmt):
        stmt = stmt.where(TaskRow.owner_id == self.owner)
        if not self.scope.main:
            stmt = stmt.where(TaskRow.topic_id == self.scope.topic_id)
        return stmt

    def _query(self):
        return self._accessible(
            select(TaskRow, TaskRevision, Topic.name)
            .join(TaskRevision, TaskRevision.task_id == TaskRow.id)
            .outerjoin(Topic, (Topic.id == TaskRow.topic_id) & (Topic.owner_id == self.owner))
        )

    def tasks(self, *, include_closed=False) -> list[Task]:
        stmt = self._query().where(TaskRow.version == TaskRevision.version)
        if not include_closed:
            stmt = stmt.where(TaskRevision.status.in_(OPEN))
        with self.sessions() as db:
            items = [_snapshot(*r) for r in db.execute(stmt)]
        return sorted(items, key=lambda t: (not t.active, t.data.due or "9999-12-31", -t.id))

    def revisions(self, task_id: int) -> list[Task]:
        stmt = self._query().where(TaskRow.id == task_id).order_by(TaskRevision.version.desc())
        with self.sessions() as db:
            return [_snapshot(*r) for r in db.execute(stmt)]

    def topic_name(self, topic_id: int | None) -> str | None:
        if not self.scope.main and self.scope.topic_id != topic_id:
            raise TaskConflict("只能修改当前专题的任务")
        if topic_id is None:
            return None
        with self.sessions() as db:
            return topic_for_owner(db, self.owner, topic_id).name

    def save(
        self, data: TaskDraft, *, previous: Task | None = None, interaction_id: str | None = None
    ) -> Task:
        """只由已确认的表单或聊天预览调用。一轮聊天只接受一项变更。"""
        topic = self.topic_name(data.topic_id)
        operation = interaction_id or uuid4().hex
        try:
            with self.sessions.begin() as db:
                seen = db.execute(
                    self._query().where(TaskRevision.interaction_id == operation)
                ).first()
                if seen:
                    original = _snapshot(*seen)
                    if (
                        original.data != data
                        or (previous and previous.id != original.id)
                        or seen[0].version != original.version
                    ):
                        raise TaskConflict("该轮已提交过其他变更。")
                    return original
                if previous is not None:
                    result = db.execute(
                        self._query().where(
                            TaskRow.id == previous.id, TaskRevision.version == TaskRow.version
                        )
                    ).first()
                    if (
                        not result
                        or result[0].version != previous.version
                        or result[0].topic_id != data.topic_id
                    ):
                        raise TaskConflict("任务已变化，请重新查看后再修改。")
                    row = result[0]
                    if _snapshot(*result).data == data:
                        return _snapshot(*result)
                else:
                    row = TaskRow(owner_id=self.owner, topic_id=data.topic_id, version=0)
                    db.add(row)
                row.version += 1
                row.open_title = (
                    " ".join(data.title.casefold().split()) if data.status in OPEN else None
                )
                db.flush()
                rev = TaskRevision(
                    task_id=row.id,
                    version=row.version,
                    interaction_id=operation,
                    origin="chat" if interaction_id else "manual",
                    **data.model_dump(exclude={"topic_id"}),
                )
                db.add(rev)
                db.flush()
                return _snapshot(row, rev, topic)
        except IntegrityError as exc:
            raise TaskConflict("存在同名待办或重复提交，请刷新后修改已有任务。") from exc

    def read_source(
        self, task: Task, confirm: Callable[[str], bool], *, for_model: bool
    ) -> str | None:
        """先查归属和时间。批准前 SQL 不选择 question、answer 或聊天标题。"""
        stmt = self._accessible(
            select(
                TaskRevision.interaction_id,
                ChatTurn.id,
                ChatTurn.created_at,
                Topic.name,
                ChatTurn.context_epoch,
            )
            .select_from(TaskRow)
            .join(TaskRevision, TaskRevision.task_id == TaskRow.id)
            .join(ChatTurn, ChatTurn.id == TaskRevision.turn_id)
            .join(ChatSession, ChatSession.id == ChatTurn.session_id)
            .join(ChatBinding, ChatBinding.session_id == ChatSession.id)
            .outerjoin(Topic, (Topic.id == ChatBinding.topic_id) & (Topic.owner_id == self.owner))
            .where(
                TaskRow.id == task.id,
                TaskRevision.version == task.version,
                TaskRevision.origin == "chat",
                ChatSession.owner_id == self.owner,
                ChatBinding.owner_id == self.owner,
            )
        )
        with self.sessions() as db:
            meta = db.execute(stmt).first()
            if not meta or (for_model and meta.context_epoch != context_epoch(db, self.owner)):
                raise LookupError("这次变更没有可用的原话。")
        when = meta.created_at.replace(tzinfo=UTC).astimezone().strftime("%Y-%m-%d %H:%M")
        purpose = (
            "将向模型发送一条任务原话，仅限本轮"
            if for_model
            else "仅在本机打开一条任务原话，不发送给模型"
        )
        if not confirm(
            f"{purpose}\n来源  {meta.name or '主聊天'} · {when} · 问答 #{meta.id}\n"
            "只读取你当时发送的整条消息，可能包括其他私人内容。"
        ):
            return None
        with self.sessions() as db:
            if for_model and meta.context_epoch != context_epoch(db, self.owner):
                raise LookupError("原话的使用权限已变化。")
            question = db.scalar(
                stmt.with_only_columns(ChatTurn.question).where(
                    TaskRevision.interaction_id == meta.interaction_id, ChatTurn.id == meta.id
                )
            )
            if question is None:
                raise LookupError("原话已不可用。")
            return question
