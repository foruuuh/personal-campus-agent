"""每日简报只负责选材、排序和建议。操作仍然由原业务入口完成。"""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime
from hashlib import sha256

from app.llm import briefing
from app.services.briefing.sources import Item, Sources, collect
from app.services.briefing.store import Options, Store
from app.services.records import storage


@dataclass(frozen=True, repr=False)
class Entry:
    item: Item
    reason: str = ""
    goal: Item | None = None


@dataclass(frozen=True, repr=False)
class Digest:
    day: date
    entries: tuple[Entry, ...]
    last_sync: datetime | None
    personalized: bool
    smart: bool


def _signature(sources: Sources) -> str:
    # last_sync 改变但内容相同时仍可复用。同一编号改期、更名或撤销共享会使建议失效。
    data = json.dumps([asdict(item) for item in sources.items], sort_keys=True)
    return sha256(data.encode()).hexdigest()


def _local(items: tuple[Item, ...]) -> tuple[Entry, ...]:
    """按来源已有的排序交叉展示，给目标和相关通知留出位置。"""
    goals = {i.ref: i for i in items if i.kind == "goal"}
    tasks = [i for i in items if i.kind == "task"]
    notices = [i for i in items if i.kind == "notice" and (i.recommended or i.related)]
    rows = []
    covered = set()
    for group in (tasks[:2], notices[:2], goals.values(), tasks[2:], notices[2:]):
        for item in group:
            if item.ref in covered:
                continue
            goal = next((goals[g] for g in item.related if g in goals), None)
            if goal:
                covered.add(goal.ref)
            rows.append(Entry(item, goal=goal))
            if len(rows) == 5:
                return tuple(rows)
    return tuple(rows)


def _resolve(items: tuple[Item, ...], picks: tuple[briefing.Pick, ...]) -> tuple[Entry, ...]:
    by_ref = {i.ref: i for i in items}
    return tuple(Entry(by_ref[p.ref], p.reason, by_ref.get(p.goal_ref)) for p in picks)


class DailyBriefing:
    def __init__(self, sessions, owner, *, clock: Callable[[], datetime] = datetime.now):
        self._sessions = sessions
        self._owner = owner
        self._clock = clock
        self._store = Store(sessions, owner)

    def options(self) -> Options:
        return self._store.options()

    def configure(self, options: Options):
        return self._store.configure(options)

    def _due(self, now, options):
        return (
            options.enabled
            and (now.hour, now.minute) >= (options.hour, options.minute)
            and not self._store.delivered(now.date())
        )

    def _cached(self, day, signature, items):
        raw = self._store.load_plan(day, signature)
        if raw is not None:
            try:
                picks = tuple(briefing.Pick(**p) for p in json.loads(raw))
                return _resolve(items, picks)
            except (ValueError, TypeError, KeyError):
                pass
        return None

    @storage
    def build(self, *, automatic=False, online=False, active=lambda: True) -> Digest | None:
        """自动任务遵守提醒时间。主动查看和自动整理共用当天一次的模型额度。"""
        now = self._clock()
        day = now.date()
        options = self.options()
        if not active() or (automatic and not self._due(now, options)):
            return None
        sources = collect(self._sessions, self._owner, now)
        entries = None
        if online and options.use_model and sources.items:
            signature = _signature(sources)
            entries = self._cached(day, signature, sources.items)
            if entries is None and active() and self._store.claim_model(day):

                def current():
                    return (
                        active()
                        and self._clock().date() == day
                        and self.options() == options
                        and collect(self._sessions, self._owner, self._clock()).items
                        == sources.items
                    )

                def check_cancelled():
                    if not active():
                        raise InterruptedError

                try:
                    picks = briefing.plan(
                        sources.items, day=day, current=current, check_cancelled=check_cancelled
                    )
                except InterruptedError:
                    return None
                except Exception:
                    # 兼容接口或模型配置异常仍可使用本地资料；错误正文可能含有个人内容。
                    picks = None
                if not active() or self._clock().date() != day or self.options() != options:
                    return None
                latest = collect(self._sessions, self._owner, self._clock())
                if picks is not None and latest.items == sources.items:
                    self._store.save_plan(
                        day, signature, json.dumps([asdict(p) for p in picks], ensure_ascii=False)
                    )
                    entries = self._cached(day, signature, sources.items)
                sources = latest
        if not active() or day != self._clock().date():
            return None
        return Digest(
            day,
            _local(sources.items) if entries is None else entries,
            sources.last_sync,
            sources.personalized,
            entries is not None,
        )

    def claim(self, digest: Digest) -> bool:
        """待界面可展示时才领取。空简报不打扰，跨日或切换设置后重新判断。"""
        now = self._clock()
        return bool(
            digest.entries
            and digest.day == now.date()
            and self._due(now, self.options())
            and self._store.claim_delivery(digest.day)
        )
