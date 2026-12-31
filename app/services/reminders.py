"""本机待办提醒。到期判断使用电脑本地时间，稍后提醒的绝对时刻用 UTC 保存。"""

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import and_, exists, literal, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import aliased

from app.db.history import MAIN
from app.db.models import ReminderSettings, SportsPlan, TaskReminderState, TaskRevision, TaskRow
from app.db.tasks import OPEN, Task, TaskBoard, TaskConflict, _snapshot, deadline_passed
from app.services.records import TaskService, storage


@dataclass(frozen=True, slots=True)
class ReminderOptions:
    enabled: bool = True
    lead_minutes: int = 30
    daily_hour: int = 9
    desktop_alerts: bool = False

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.desktop_alerts) is not bool:
            raise ValueError("请选择是否开启提醒。")
        if type(self.lead_minutes) is not int or not 0 <= self.lead_minutes <= 1440:
            raise ValueError("提前提醒时间应在 0 到 1440 分钟之间。")
        if type(self.daily_hour) is not int or not 0 <= self.daily_hour <= 23:
            raise ValueError("请选择 0 到 23 点之间的整点。")


@dataclass(frozen=True, slots=True, repr=False)
class TaskReminder:
    task: Task
    kind: Literal["soon", "today", "overdue"]
    observed_at: datetime = field(default_factory=datetime.now, compare=False)


def _local(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now()
    return value.astimezone().replace(tzinfo=None) if value.tzinfo else value


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None)


def _kind(due: str, now: datetime, settings: ReminderOptions):
    if deadline_passed(due, now):
        return "overdue"
    when = datetime.fromisoformat(due)
    if " " in due:
        if when - now <= timedelta(minutes=settings.lead_minutes):
            return "soon"
    elif when.date() == now.date() and now.hour >= settings.daily_hour:
        return "today"
    return None


class ReminderService:
    def __init__(self, sessions, owner: int):
        self._sessions = sessions
        self._owner = owner
        self._board = TaskBoard(sessions, owner, MAIN)
        self.board = TaskService(self._board)

    def _options(self, db) -> ReminderOptions:
        row = db.get(ReminderSettings, self._owner)
        if row is None:
            return ReminderOptions()
        return ReminderOptions(row.enabled, row.lead_minutes, row.daily_hour, row.desktop_alerts)

    @storage
    def options(self) -> ReminderOptions:
        with self._sessions() as db:
            return self._options(db)

    @storage
    def configure(self, options: ReminderOptions) -> ReminderOptions:
        if not isinstance(options, ReminderOptions):
            raise ValueError("提醒设置无效。")
        with self._sessions.begin() as db:
            db.merge(ReminderSettings(owner_id=self._owner, **asdict(options)))
        return options

    def task_query(self):
        """提醒和每日简报共用的当前版本、未关闭、非场馆任务投影。"""
        # 检查投递后所有修订，避免仅更新进度就再次推送，也能识别改期后改回原时间。
        revision = aliased(TaskRevision)
        changed = exists().where(
            revision.task_id == TaskRow.id,
            revision.version >= TaskReminderState.version,
            or_(revision.due.is_distinct_from(TaskRevision.due), revision.status.not_in(OPEN)),
        )
        # 场馆提醒独立管理。已结束的预约会移除计划，需同时核对原始联动记录。
        linked = exists().where(
            revision.task_id == TaskRow.id,
            revision.version == 1,
            revision.interaction_id.startswith("sports-"),
        )
        plan = exists().where(SportsPlan.owner_id == self._owner, SportsPlan.task_id == TaskRow.id)
        return (
            self._board._query()
            .outerjoin(
                TaskReminderState,
                (TaskReminderState.task_id == TaskRow.id)
                & (TaskReminderState.owner_id == self._owner),
            )
            .add_columns(TaskReminderState, changed)
            .where(
                TaskRow.version == TaskRevision.version,
                TaskRevision.status.in_(OPEN),
                ~linked,
                ~plan,
            )
        )

    @storage
    def poll(self, now: datetime | None = None) -> tuple[TaskReminder, ...]:
        """先读后领。空轮询不写库，多窗口同时轮询时只有领取成功的窗口提示。"""
        candidates = self._scan(_local(now), deliver=True)
        if not candidates:
            return ()
        with self._sessions.begin() as db:
            return tuple(item for item, state in candidates if self._claim(db, item, state))

    def _claim(self, db, item: TaskReminder, state: TaskReminderState | None) -> bool:
        # 用任务版本与上次投递快照一并做条件写入。读完后若有人已领取、改期、
        # 选择保留或推迟，旧快照一律失效。写事务不先持有 SQLite 读锁。
        live = select(TaskRow.owner_id, TaskRow.id, TaskRow.version, literal(item.kind)).where(
            TaskRow.owner_id == self._owner,
            TaskRow.id == item.task.id,
            TaskRow.version == item.task.version,
        )
        stmt = insert(TaskReminderState).from_select(
            ["owner_id", "task_id", "version", "stage"], live
        )
        if state is None:
            stmt = stmt.on_conflict_do_nothing()
        else:
            stmt = stmt.on_conflict_do_update(
                index_elements=["owner_id", "task_id"],
                set_={"version": item.task.version, "stage": item.kind, "resume_at": None},
                where=and_(
                    TaskReminderState.version == state.version,
                    TaskReminderState.stage == state.stage,
                    TaskReminderState.resume_at == state.resume_at,
                ),
            )
        return db.execute(stmt).rowcount == 1

    @storage
    def list_pending(self, now: datetime | None = None) -> tuple[TaskReminder, ...]:
        """手动整理不消费投递机会，也不受自动提醒开关和逾期静默时段影响。"""
        return tuple(item for item, _ in self._scan(_local(now), deliver=False))

    def _scan(self, now: datetime, *, deliver: bool):
        result = []
        with self._sessions() as db:
            settings = self._options(db)
            if deliver and not settings.enabled:
                return ()
            horizon = now + timedelta(minutes=settings.lead_minutes)
            query = self.task_query().where(
                TaskRevision.due.is_not(None),
                TaskRevision.due <= horizon.isoformat(" ", "minutes"),
            )
            query = query.order_by(TaskRevision.due, TaskRow.id)
            for row, rev, topic, state, changed in db.execute(query):
                kind = _kind(rev.due, now, settings)
                if not kind:
                    continue
                stage = state.stage if state and not changed else None
                if stage == "kept" or (stage == "snoozed" and state.resume_at > _utc(now)):
                    continue
                if deliver:
                    if stage in (kind, "overdue"):
                        continue
                    if (
                        kind == "overdue"
                        and " " not in rev.due
                        and now.hour < settings.daily_hour
                        and stage != "snoozed"
                    ):
                        continue
                result.append((TaskReminder(_snapshot(row, rev, topic), kind, now), state))
        return result

    @storage
    def _decide(self, reminder: TaskReminder, stage: str, resume_at=None):
        task = reminder.task
        with self._sessions.begin() as db:
            result = db.execute(self.task_query().where(TaskRow.id == task.id)).first()
            if not result or result[0].version != task.version or result[1].due != task.data.due:
                raise TaskConflict("待办已变化，请重新查看提醒。")
            state = result[3]
            if state is None:
                state = TaskReminderState(owner_id=self._owner, task_id=task.id)
                db.add(state)
            state.version = task.version
            state.stage = stage
            state.resume_at = resume_at

    def keep(self, reminder: TaskReminder) -> None:
        """保留待办并静默当前截止点，改期后重新参与提醒。"""
        self._decide(reminder, "kept")

    def snooze(self, reminder: TaskReminder, until: datetime) -> None:
        if not isinstance(until, datetime) or _utc(until) <= _utc(reminder.observed_at):
            raise ValueError("稍后提醒时间应晚于本次提醒。")
        self._decide(reminder, "snoozed", _utc(until))
