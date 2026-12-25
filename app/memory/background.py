"""每个本机账户一条学习队列。后台只持有不可变快照，不能调用聊天工具或 UI。"""

import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import date, time
from threading import Condition, Lock, Thread
from uuid import uuid4

from app.db import claims, profiles
from app.db.history import ChatScope
from app.db.models import (
    ChatBinding,
    ChatSession,
    ChatTurn,
    MemorySource,
    PortraitOptOut,
    User,
)
from app.db.portrait import CATEGORIES, SCENES, Learning, Portrait, display, slot_for
from app.memory.agent import MemoryAgent
from app.memory.consolidation import archive
from app.memory.decisions import resolve_decision
from app.memory.receipts import preview_fields
from app.memory.schemas import PROFILE_FIELDS, Observation
from app.memory.store import options

log = logging.getLogger("campus.learning")


@dataclass(frozen=True)
class LearningSource:
    interaction: str
    epoch: int
    scope: ChatScope
    chat_id: str | None = None
    turn_id: int | None = None

    def valid(self, db, owner):
        if claims.context_epoch(db, owner) != self.epoch:
            return False
        if self.turn_id is None:
            return self.chat_id is None
        turn = db.get(ChatTurn, self.turn_id)
        chat = db.get(ChatSession, self.chat_id)
        binding = db.get(ChatBinding, self.chat_id)
        return bool(
            chat
            and chat.owner_id == owner
            and turn
            and turn.session_id == chat.id
            and turn.allow_context
            and turn.context_epoch == self.epoch
            and (
                self.scope.independent
                if binding is None
                else (
                    binding.owner_id == owner
                    and not self.scope.independent
                    and binding.topic_id == self.scope.topic_id
                )
            )
        )


@dataclass(frozen=True, repr=False)
class LearningJob:
    source: LearningSource
    agent: MemoryAgent
    today: date
    question: str
    answer: str
    history: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, repr=False)
class Suggestion:
    source: LearningSource
    key: tuple
    preview: str
    value: str | int | Observation
    previous: object = None
    id: str = field(default_factory=lambda: uuid4().hex, compare=False)


class BackgroundMemory:
    """单工作线程，按提交顺序处理。网络等待不占用数据库连接或队列锁。"""

    def __init__(self, sessions, owner: int):
        self.sessions, self.owner = sessions, owner
        self.store = Portrait(sessions, owner)
        self._queue = deque(maxlen=32)
        self._pending = {}
        # 投递只碰队列锁，数据库被占用时也不阻塞下一条消息入队。
        self._queue_lock = Condition()
        self._lock = Lock()
        self._generation = 0
        self._running = self._closed = False

    def submit(self, job: LearningJob):
        with self._queue_lock:
            if self._closed:
                return
            if len(self._queue) == self._queue.maxlen:
                log.warning("学习队列已满，跳过最早尚未开始的提取。")
            self._queue.append(job)
            if not self._running:
                self._running = True
                try:
                    Thread(target=self._run, name="memory-agent", daemon=True).start()
                except RuntimeError:
                    self._running = False
                    self._queue.clear()
                    log.warning("后台线程不可用，跳过本轮学习。")

    def cancel(self, *, close=False):
        """关闭自动提取或退出时使在途结果失效，不等待网络。"""
        with self._lock, self._queue_lock:
            self._closed |= close
            self._generation += 1
            self._queue.clear()
            self._pending.clear()

    def wait_idle(self, timeout=None):
        with self._queue_lock:
            return self._queue_lock.wait_for(lambda: not self._running, timeout)

    def _run(self):
        while True:
            with self._queue_lock:
                if not self._queue:
                    self._running = False
                    self._queue_lock.notify_all()
                    return
                job = self._queue.popleft()
                generation = self._generation
            try:
                self._process(job, generation)
            except Exception as exc:  # 后台错误不得中断后续问答，也不打印原话。
                log.warning("跳过本轮学习 · %s", type(exc).__name__)

    def _process(self, job, generation):
        src = job.source
        with self._lock:
            if generation != self._generation:
                return
            with self.sessions() as db:
                if not src.valid(db, self.owner):
                    return
                if src.turn_id:
                    turn = db.get(ChatTurn, src.turn_id)
                    if (turn.question, turn.answer) != (job.question, job.answer):
                        return
        result = job.agent.analyze(
            job.question, today=job.today, answer=job.answer, history=job.history
        )
        if result.status in ("failed", "skipped") or result.intent.kind in ("blocked", "material"):
            return
        with self._lock:
            if generation != self._generation:
                return
            with self.sessions.begin() as db:
                if not src.valid(db, self.owner):
                    return
                proposals = list(self._fields(db, src, result))
                if result.portrait:
                    proposals.extend(self._portrait(db, job, result.portrait))
            for item in proposals:
                self._pending[item.key] = item
            while len(self._pending) > 64:
                del self._pending[next(iter(self._pending))]

    def _fields(self, db, src, result):
        values = {**result.draft.profile, **result.draft.preferences, **result.review_only}
        for key, value in values.items():
            plan = (result.decisions or {}).get(key)
            if not plan:
                continue
            previous = self._current(db, key)
            decision = resolve_decision(key, value, previous, plan)
            if decision.action == "IGNORE":
                continue
            preview = preview_fields({key: value})
            if decision.previous is not None:
                preview += "\n原记录 · " + preview_fields({key: decision.previous})
            if decision.action == "ASK":
                preview = "请核对是否作为长期信息保存\n" + preview
            yield Suggestion(src, (key,), preview, value, previous)

    def _current(self, db, key):
        row = (
            db.get(User, self.owner)
            if key in PROFILE_FIELDS
            else profiles.get_stored_preferences(db, self.owner, None)
        )
        return claims.snapshot(row, [key])[key]

    def _portrait(self, db, job, plan):
        src = job.source
        config = options(db, self.owner)
        seen = {}
        for item in plan.signals:
            if (
                item.subject != "self"
                or item.basis == "exception"
                or not item.evidence.strip()
                or item.evidence not in job.question
                or (item.scope == "topic" and not src.scope.topic_id)
                or db.get(PortraitOptOut, (self.owner, item.category))
            ):
                continue
            if item.category == "preference":
                if plan.one_off or (
                    item.basis == "request" and not (config.background and item.repeatable)
                ):
                    continue
            elif item.basis == "request" or item.value not in item.evidence:
                continue
            try:
                slot = slot_for(item.category, item.value)
            except ValueError:
                continue
            scope = src.scope.topic_id if item.scope == "topic" else 0
            key = (scope, plan.scene, slot)
            if key in seen and seen[key] != item:
                seen[key] = None
            else:
                seen[key] = item

        automatic = []
        for key, item in seen.items():
            if item is None:
                continue
            scope, scene, slot = key
            prior = self.store.find_slot(db, scope, scene, slot)
            if prior and (
                prior.local_only
                or prior.basis in ("confirmed", "corrected")
                or prior.core_version is not None
            ):
                continue
            if item.basis == "request":
                if not prior or prior.basis in ("pending", "inferred"):
                    automatic.append(item)
                continue
            if prior and prior.value == item.value and prior.basis != "pending":
                continue
            if not prior and (
                item.category == "preference"
                and item.basis == "explicit"
                or config.auto_notes
                and item.low_risk
                and item.category in ("interest", "skill")
                and item.basis == "explicit"
            ):
                automatic.append(item)
                continue
            preview = f"{CATEGORIES[item.category]} · {SCENES[scene]} · {'专题' if scope else '全局'} · {display(item)}"
            if prior:
                preview += "\n原记录 · " + display(prior)
            yield Suggestion(src, key, preview, item, (prior.id, prior.version) if prior else None)
        if automatic:
            batch = Learning(
                plan.scene, tuple(automatic), src.interaction, src.epoch, src.scope.topic_id
            )
            if src.turn_id:
                archive(db, self.sessions, self.owner, db.get(ChatTurn, src.turn_id), batch)
            else:
                self.store.apply(db, batch, None)

    def _valid(self, db, item):
        if not item.source.valid(db, self.owner):
            return False
        if isinstance(item.value, Observation):
            if db.get(PortraitOptOut, (self.owner, item.value.category)):
                return False
            prior = self.store.find_slot(db, *item.key)
            return ((prior.id, prior.version) if prior else None) == item.previous and not (
                prior and prior.local_only
            )
        return self._current(db, item.key[0]) == item.previous

    def suggestions(self):
        with self._lock:
            if self._pending:
                with self.sessions() as db:
                    self._pending = {k: v for k, v in self._pending.items() if self._valid(db, v)}
            return tuple(self._pending.values())

    @property
    def pending_count(self):
        # 数量仅用于界面提示，真正审核前会重新读取并验证条目。
        return len(self._pending)

    def decide(self, item: Suggestion, accept: bool):
        """仅由本机审核入口调用。在用户决定后重读来源、权限与旧值。"""
        with self._lock:
            if self._pending.get(item.key) is not item:
                return False
            if not accept:
                del self._pending[item.key]
                return True
            with self.sessions.begin() as db:
                saved = self._valid(db, item) and self._save(db, item)
            del self._pending[item.key]
            return saved

    def _save(self, db, item):
        src = item.source
        if isinstance(item.value, Observation):
            batch = Learning(
                item.key[1], (item.value,), src.interaction, src.epoch, src.scope.topic_id
            )
            return bool(self.store.apply(db, batch, src.turn_id))
        key = item.key[0]
        # 一次审核一项，每次写入有独立的来源编号，均回链到原归档轮次。
        event = claims.WriteSource("chat", expected={key: item.previous}, epoch=src.epoch)
        if key in PROFILE_FIELDS:
            profiles.update_profile(db, self.owner, source=event, **{key: item.value})
        else:
            if db.get(User, self.owner) is None:
                profiles.save_profile(db, self.owner, "我")
            value = time.fromisoformat(item.value) if key == "study_end" else item.value
            profiles.set_preferences(db, self.owner, source=event, **{key: value})
        db.flush()
        if src.turn_id:
            row = db.get(MemorySource, event.id)
            row.turn_id = src.turn_id
            row.archived_at = db.get(ChatTurn, src.turn_id).created_at
        return True
