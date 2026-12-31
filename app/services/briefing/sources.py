"""每日简报的本机候选。只读当前工作区，保留来源编号供展示前复核。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import case, or_, select
from sqlalchemy.orm import load_only

from app.campus.szu.inbox import NoticeInbox
from app.campus.szu.recommend import _match, _text, recommendations
from app.db.models import PortraitEntry, SZUNoticeRow, TaskRevision, TaskRow
from app.db.portrait import SCENES, Portrait
from app.db.tasks import PRIORITY
from app.services.reminders import ReminderService, _utc

# 限制后台模型输入。未命中字面关键词的近期标题也保留给语义判断。
MAX_GOALS = 6
MAX_TASKS = 12
MAX_NOTICES = 12


@dataclass(frozen=True, slots=True, repr=False)
class Item:
    ref: str
    kind: Literal["task", "notice", "goal"]
    title: str
    detail: str = ""
    related: tuple[str, ...] = ()
    recommended: bool = False


@dataclass(frozen=True, slots=True, repr=False)
class Sources:
    items: tuple[Item, ...]
    last_sync: datetime | None
    personalized: bool


def _goals(sessions, owner):
    p = PortraitEntry
    stmt = (
        Portrait(sessions, owner)
        ._enabled(None)
        .where(
            p.category == "goal",
            p.local_only.is_(False),
            p.basis.in_(("confirmed", "corrected", "explicit")),
        )
        .with_only_columns(p.id, p.value)
        .order_by(p.updated_at.desc(), p.id)
        .limit(MAX_GOALS * len(SCENES))  # 相同内容可能同时出现在不同场景
    )
    goals = {}
    with sessions() as db:
        for key, value in db.execute(stmt):
            goals.setdefault(_text(value), Item(f"g:{key}", "goal", value))
            if len(goals) == MAX_GOALS:
                break
    return goals


def _related(title, goals):
    text = _text(title)
    return tuple(
        goal.ref for topic, goal in goals.items() if len(topic) >= 2 and _match(topic, text)
    )


def _tasks(sessions, owner, now, goals):
    # 定时待办精确到分钟，全天待办保留到当天结束。普通无日期待办只看近期更新。
    t = TaskRevision
    today = now.date()
    day = today.isoformat()
    end = (today + timedelta(days=7)).isoformat()
    today_first = case((t.due.startswith(day), 0), else_=1)
    priority = case((t.priority == "high", 0), (t.priority == "medium", 1), else_=2)
    stmt = (
        ReminderService(sessions, owner)
        .task_query()
        .options(load_only(TaskRow.id), load_only(t.title, t.due, t.priority))
        .where(
            or_(
                t.due == day,
                (t.due > now.isoformat(" ", "minutes")) & (t.due < end),
                t.due.is_(None)
                & ((t.priority == "high") | (t.created_at >= _utc(now - timedelta(days=7)))),
            )
        )
        .order_by(today_first, priority, t.due.is_(None), t.due, t.created_at.desc(), TaskRow.id)
        .execution_options(yield_per=MAX_TASKS)
    )
    result = []
    with sessions() as db:
        for row, revision, _, state, changed in db.execute(stmt):
            if (
                state
                and not changed
                and (
                    state.stage in ("kept", "overdue")
                    or (state.stage == "snoozed" and state.resume_at > _utc(now))
                )
            ):
                continue
            due = f"{revision.due} 截止" if revision.due else "未设截止时间"
            result.append(
                Item(
                    f"t:{row.id}",
                    "task",
                    revision.title,
                    f"{PRIORITY[revision.priority]} · {due}",
                    _related(revision.title, goals),
                )
            )
            if len(result) == MAX_TASKS:
                break
    return result


def _notices(inbox, now, goals):
    # 列表日期可能是未来活动日期。只有近期首次入库时才纳入此类及无日期公文。
    n = SZUNoticeRow
    today = now.date()
    yesterday = today - timedelta(days=1)
    start = _utc(datetime.combine(yesterday, datetime.min.time()))
    stmt = (
        select(n.notice_id, n.title, n.category, n.listed_on)
        .where(
            n.owner_id == inbox.owner_id,
            n.read_at.is_(None),
            or_(
                n.listed_on.between(yesterday, today),
                (n.listed_on.is_(None) | (n.listed_on > today)) & (n.first_seen_at >= start),
            ),
        )
        .order_by(n.first_seen_at.desc(), n.listed_on.desc(), n.notice_id.desc())
        .limit(120)
    )
    with inbox.sessions() as db:
        rows = db.execute(stmt).all()
    hits = recommendations(inbox, new_ids=tuple(row.notice_id for row in rows))
    result = []
    for key, title, category, listed in rows:
        title = " ".join(title.split())
        if not title or len(title) > 500:
            continue
        result.append(
            Item(
                f"n:{key}",
                "notice",
                title,
                f"{category} · {listed or '日期未列明'}",
                _related(title, goals),
                key in hits,
            )
        )
    result.sort(key=lambda item: (not item.related, not item.recommended))
    return result[:MAX_NOTICES]


def collect(sessions, owner: int, now: datetime) -> Sources:
    """按本机时间整理近期待办、未读公文和可共享的全局目标，不同步、不标记已读。"""
    inbox = NoticeInbox(sessions, owner_id=owner)
    prefs = inbox.options()
    goals = _goals(sessions, owner)
    tasks = _tasks(sessions, owner, now, goals)
    notices = _notices(inbox, now, goals) if prefs.personalized else []
    return Sources((*tasks, *notices, *goals.values()), prefs.last_sync, prefs.personalized)
