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

Priority = Literal["high", "medium", "low"]
PRIORITY = {"high": "高优先级", "medium": "中优先级", "low": "低优先级"}
Status = Literal["todo", "doing", "done", "cancelled"]
STATUS = {"todo": "待开始", "doing": "进行中", "done": "已完成", "cancelled": "已取消"}
OPEN = ("todo", "doing")


def deadline_passed(due: str, now: datetime) -> bool:
    """带时刻的待办精确到分钟，全天待办过了当日才算逾期。"""
    if " " in due:
        return now >= datetime.fromisoformat(due)
    return now.date() > date.fromisoformat(due)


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
    priority: Priority = "medium"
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

    def overdue_days(self, today: date) -> int:
        """按本地日历计算。尚未到期、今天到期或已经结束均为零。"""
        if not self.active or not self.data.due:
            return 0
        return max(0, (today - date.fromisoformat(self.data.due[:10])).days)

    def overdue(self, today: date, *, now: datetime | None = None) -> bool:
        if not self.active or not self.data.due:
            return False
        now = now or datetime.now()
        # 对历史日期的查询没有时刻依据，仍按日历计算。
        if now.date() != today:
            return self.overdue_days(today) > 0
        return deadline_passed(self.data.due, now)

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


def describe(data: TaskDraft, topic: str | None, *, due_label: str | None = None) -> str:
    return (
        f"「{topic or '主聊天'}」{data.title} · {STATUS[data.status]} · {PRIORITY[data.priority]}\n"
        f"截止  {due_label or data.due or '未设置'}\n进展  {data.progress or '未记录'}\n"
        f"前置事项  {data.dependency or '无'}"
    )


def _snapshot(row: TaskRow, rev: TaskRevision, topic: str | None) -> Task:
    data = TaskDraft(
        title=rev.title,
        status=rev.status,
        priority=rev.priority,
        due=rev.due,
        progress=rev.progress,
        dependency=rev.dependency,
        topic_id=row.topic_id,
    )
    return Task(
        row.id, rev.version, data, topic, rev.created_at, rev.origin, rev.turn_id, rev.archived_at
    )


def title_key(title: str) -> str:
    return " ".join(title.casefold().split())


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
        self,
        data: TaskDraft,
        *,
        previous: Task | None = None,
        interaction_id: str | None = None,
        epoch: int | None = None,
    ) -> Task:
        return self._commit(
            (data,),
            previous=(previous,) if previous else (),
            interaction_id=interaction_id,
            epoch=epoch,
        )[0]

    def cancel_tasks(
        self,
        tasks: tuple[Task, ...],
        *,
        interaction_id: str | None = None,
        epoch: int | None = None,
    ) -> list[Task]:
        """只移出当前清单。保留变更历史，任一版本失效时整批回滚。"""
        if (
            not tasks
            or len({t.id for t in tasks}) != len(tasks)
            or any(not t.active for t in tasks)
        ):
            raise TaskConflict("请核对要删除的未完成待办。")
        drafts = tuple(t.data.model_copy(update={"status": "cancelled"}) for t in tasks)
        return self._commit(drafts, previous=tasks, interaction_id=interaction_id, epoch=epoch)

    def add_confirmed(
        self, drafts: tuple[TaskDraft, ...], *, interaction_id: str, epoch: int
    ) -> list[Task]:
        """新建待办按卡片顺序一次提交。过期、重复或跨范围时整批回滚。"""
        if (
            not 1 <= len(drafts) <= 20
            or not interaction_id
            or any(d.status != "todo" for d in drafts)
        ):
            raise TaskConflict("请确认要添加的待办。")
        if any(d.topic_id != drafts[0].topic_id for d in drafts):
            raise TaskConflict("同一批待办只能添加到一个专题或主聊天。")
        return self._commit(drafts, previous=(), interaction_id=interaction_id, epoch=epoch)

    def _commit(
        self,
        drafts: tuple[TaskDraft, ...],
        *,
        previous: tuple[Task, ...],
        interaction_id: str | None,
        epoch: int | None = None,
    ) -> list[Task]:
        operation = interaction_id or uuid4().hex
        topics = {key: self.topic_name(key) for key in {d.topic_id for d in drafts}}
        try:
            with self.sessions.begin() as db:
                if epoch is not None and context_epoch(db, self.owner) != epoch:
                    raise TaskConflict("授权已变化，请重新核对待办。")
                seen = db.execute(
                    self._query()
                    .where(TaskRevision.interaction_id == operation)
                    .order_by(TaskRevision.batch_index)
                ).all()
                if seen:
                    original = [_snapshot(*r) for r in seen]
                    if (
                        tuple(t.data for t in original) != drafts
                        or (previous and [t.id for t in previous] != [t.id for t in original])
                        or any(r[0].version != r[1].version for r in seen)
                    ):
                        raise TaskConflict("该轮已提交过其他变更。")
                    return original
                saved = []
                for index, data in enumerate(drafts):
                    topic = topics[data.topic_id]
                    if previous:
                        prior = previous[index]
                        result = db.execute(
                            self._query().where(
                                TaskRow.id == prior.id, TaskRevision.version == TaskRow.version
                            )
                        ).first()
                        if (
                            not result
                            or result[0].version != prior.version
                            or result[0].topic_id != data.topic_id
                        ):
                            raise TaskConflict("任务已变化，请重新查看后再修改。")
                        row = result[0]
                        if _snapshot(*result).data == data:
                            saved.append(_snapshot(*result))
                            continue
                    else:
                        row = TaskRow(owner_id=self.owner, topic_id=data.topic_id, version=0)
                        db.add(row)
                    row.version += 1
                    row.open_title = title_key(data.title) if data.status in OPEN else None
                    db.flush()
                    rev = TaskRevision(
                        task_id=row.id,
                        version=row.version,
                        interaction_id=operation,
                        batch_index=index,
                        origin="chat" if interaction_id else "manual",
                        **data.model_dump(exclude={"topic_id"}),
                    )
                    db.add(rev)
                    db.flush()
                    saved.append(_snapshot(row, rev, topic))
                return saved
        except IntegrityError as exc:
            raise TaskConflict("存在同名待办或重复提交，请刷新后修改已有任务。") from exc

    def read_source(
        self,
        task: Task,
        confirm: Callable[[str], bool],
        *,
        for_model: bool,
        current_chat: str | None = None,
    ) -> str | None:
        """原话已在当前会话可回放时可直接读取。其余情况先核对来源再询问。"""
        stmt = self._accessible(
            select(
                TaskRevision.interaction_id,
                ChatTurn.id,
                ChatTurn.session_id,
                ChatTurn.allow_context,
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
        in_context = current_chat == meta.session_id and (not for_model or meta.allow_context)
        if not in_context and not confirm(
            f"{purpose}\n来源  {meta.name or '主聊天'} · {when} · 问答 #{meta.id}\n"
            "只读取你当时发送的整条消息，可能包括其他私人内容。"
        ):
            return None
        with self.sessions() as db:
            if for_model and meta.context_epoch != context_epoch(db, self.owner):
                raise LookupError("原话的使用权限已变化。")
            question = db.scalar(
                stmt.with_only_columns(ChatTurn.question).where(
                    TaskRevision.interaction_id == meta.interaction_id,
                    ChatTurn.id == meta.id,
                    ChatTurn.session_id == meta.session_id,
                    ChatTurn.allow_context == meta.allow_context,
                )
            )
            if question is None:
                raise LookupError("原话已不可用。")
            return question
