"""动态画像。只累计当前用户消息的证据，不读取历史批量推断。"""

import json
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import delete, func, select, update

from app.db.claims import context_epoch, invalidate_context, invalidate_related
from app.db.history import topic_for_owner
from app.db.models import (
    ChatSession,
    ChatTurn,
    MemoryJob,
    MemoryRecordRow,
    PortraitEntry,
    PortraitEvidence,
    PortraitOptOut,
    utc_now,
)

SCENES = {
    "coding": "编程实现",
    "architecture": "架构讨论",
    "study": "学习",
    "writing": "写作",
    "planning": "规划",
    "general": "日常",
}
CATEGORIES = {
    "preference": "协作偏好",
    "interest": "兴趣",
    "skill": "能力自述",
    "goal": "目标",
    "habit": "习惯",
}
BASIS = {
    "pending": "待核实",
    "inferred": "自动归纳",
    "explicit": "本人明示",
    "confirmed": "本人确认",
    "corrected": "本人更正",
}
# 自动适配只允许以下有限的协作方式，绝不将模型生成的自由文本当作指令。
STYLES = {
    "code_first": ("order", "先给实现，再讲解"),
    "explain_first": ("order", "先讲思路，再实现"),
    "hands_on": ("author", "让我自己动手"),
    "provide": ("author", "由助手给出实现"),
    "concise": ("length", "简洁回答"),
    "detailed": ("length", "详细解释"),
    "example_first": ("teaching", "先举例再讲解"),
    "hint_first": ("teaching", "先给提示"),
}


def display(entry):
    return STYLES[entry.value][1] if entry.category == "preference" else entry.value


def slot_for(category, value):
    # slot 仅供同场景完全相同的内容去重。语义修订绑定稳定的 series 与版本。
    if category not in CATEGORIES or not value or not value.isprintable() or len(value) > 500:
        raise ValueError("请填写 1 到 500 个可见字符。")
    if category == "preference":
        if value not in STYLES:
            raise ValueError("请选择有效的协作方式。")
        return STYLES[value][0]
    return category + ":" + value.casefold()


@dataclass(frozen=True)
class Learning:
    scene: str
    signals: tuple
    interaction_id: str
    epoch: int
    topic: int | None


class Portrait:
    def __init__(self, sessions, owner):
        self.sessions, self.owner = sessions, owner

    def _checked(self, db, entry):
        row = db.get(PortraitEntry, entry.id)
        if not row or row.owner_id != self.owner or row.version != entry.version:
            raise ValueError("画像已变化，请重新打开后核对。")
        return row

    def entries(self):
        with self.sessions() as db:
            return list(
                db.scalars(
                    select(PortraitEntry)
                    .where(PortraitEntry.owner_id == self.owner)
                    .order_by(PortraitEntry.updated_at.desc(), PortraitEntry.id)
                )
            )

    def sources(self, entry):
        with self.sessions() as db:
            self._checked(db, entry)
            return db.execute(
                select(PortraitEvidence, ChatSession.id)
                .outerjoin(ChatTurn, ChatTurn.id == PortraitEvidence.turn_id)
                .outerjoin(
                    ChatSession,
                    (ChatSession.id == ChatTurn.session_id) & (ChatSession.owner_id == self.owner),
                )
                .where(PortraitEvidence.entry_id == entry.id)
                .order_by(PortraitEvidence.created_at.desc())
            ).all()

    def original(self, entry, source_id):
        with self.sessions() as db:
            self._checked(db, entry)
            return db.scalar(
                select(ChatTurn.question)
                .join(ChatSession)
                .join(PortraitEvidence, PortraitEvidence.turn_id == ChatTurn.id)
                .where(
                    PortraitEvidence.entry_id == entry.id,
                    PortraitEvidence.interaction_id == source_id,
                    ChatSession.owner_id == self.owner,
                )
            )

    def disabled(self):
        with self.sessions() as db:
            return set(
                db.scalars(
                    select(PortraitOptOut.category).where(PortraitOptOut.owner_id == self.owner)
                )
            )

    def set_learning(self, category, enabled):
        if category not in CATEGORIES:
            raise ValueError("未知维度")
        with self.sessions.begin() as db:
            opt = db.get(PortraitOptOut, (self.owner, category))
            if not enabled and not opt:
                db.execute(
                    update(PortraitEntry)
                    .where(PortraitEntry.owner_id == self.owner, PortraitEntry.category == category)
                    .values(core_version=None)
                )
                db.add(PortraitOptOut(owner_id=self.owner, category=category))
                invalidate_context(db, self.owner)
            elif enabled and opt:
                db.delete(opt)

    def _enabled(self, topic):
        disabled = select(PortraitOptOut.category).where(PortraitOptOut.owner_id == self.owner)
        return select(PortraitEntry).where(
            PortraitEntry.owner_id == self.owner,
            PortraitEntry.scope.in_([0, topic or 0]),
            PortraitEntry.basis != "pending",
            PortraitEntry.category.not_in(disabled),
        )

    def has_active(self, topic):
        """普通问句只需判断有没有可用画像，不预读任何个人内容。"""
        stmt = self._enabled(topic).where(PortraitEntry.local_only.is_(False))
        with self.sessions() as db:
            return db.scalar(select(stmt.exists()))

    def notice_topics(self):
        """校园消息只参考已生效的全局兴趣和目标，排除专题和仅本机查看的条目。"""
        stmt = (
            self._enabled(None)
            .where(
                PortraitEntry.category.in_(("interest", "goal")),
                PortraitEntry.local_only.is_(False),
                PortraitEntry.basis.in_(("confirmed", "corrected", "explicit")),
            )
            .order_by(PortraitEntry.updated_at.desc())
        )
        with self.sessions() as db:
            return [(CATEGORIES[r.category], r.value) for r in db.scalars(stmt)]

    def find_slot(self, db, scope, scene, slot):
        return db.scalar(
            select(PortraitEntry).where(
                PortraitEntry.owner_id == self.owner,
                PortraitEntry.scope == scope,
                PortraitEntry.scene == scene,
                PortraitEntry.slot == slot,
            )
        )

    def edit(self, *, scene, category, value, scope=0, local_only=True, previous=None):
        """本机设置、确认或更正。保护用户编辑的记录，丢弃已不再支持新值的依据。"""
        value = value.strip()
        slot = slot_for(category, value)
        if scene not in SCENES:
            raise ValueError("未知场景")
        with self.sessions.begin() as db:
            if scope:
                topic_for_owner(db, self.owner, scope)
            collision = self.find_slot(db, scope, scene, slot)
            if collision and (not previous or previous.id != collision.id):
                raise ValueError("这个范围已有同类设置，请直接更正原条目。")
            if previous:
                row = self._checked(db, previous)
                if row.category != category:
                    raise ValueError("更正时请保留原画像维度。")
                changed = (row.value, row.scene, row.category, row.scope) != (
                    value,
                    scene,
                    category,
                    scope,
                )
                if changed:
                    db.execute(delete(PortraitEvidence).where(PortraitEvidence.entry_id == row.id))
                # 画像的内容版本独立于会话访问权限。更正偏好后按新版本召回，
                # 仅在撤回核心共享、改为仅本机或缩小原可见范围时使旧上下文失效。
                if row.core_version is not None or (
                    not row.local_only and (local_only or (scope and scope != row.scope))
                ):
                    invalidate_context(db, self.owner)
                row.basis = "corrected" if changed else "confirmed"
                row.core_version = None
                row.version += 1
            else:
                row = PortraitEntry(
                    id=uuid4().hex, owner_id=self.owner, version=1, basis="confirmed"
                )
                db.add(row)
            row.value, row.category, row.scope, row.scene, row.slot = (
                value,
                category,
                scope,
                scene,
                slot,
            )
            row.local_only, row.updated_at = local_only, utc_now()
            db.flush()
            db.add(PortraitEvidence(entry_id=row.id, interaction_id=uuid4().hex, origin="manual"))
            from app.memory.records import track_portrait

            track_portrait(db, row)
            return row.id

    def forget(self, entry):
        with self.sessions.begin() as db:
            row = self._checked(db, entry)
            if row.category != "preference":
                return forget_entry(db, self.owner, row)
            sources = db.scalars(
                select(PortraitEvidence.turn_id).where(PortraitEvidence.entry_id == row.id)
            )
            if row.category == "preference":
                # 同一批里可能还包含别的协作方式，只撤销同场景同槽位的未处理观察。
                jobs = select(MemoryJob).where(
                    MemoryJob.owner_id == self.owner, MemoryJob.scene == row.scene
                )
                for job in db.scalars(jobs):
                    signals = json.loads(job.signals)
                    keep = [
                        s
                        for s in signals
                        if (job.topic_id if s[1] == "topic" else 0) != row.scope
                        or STYLES[s[0]][0] != row.slot
                    ]
                    if keep:
                        job.signals = json.dumps(keep)
                    else:
                        db.delete(job)
            invalidate_related(db, self.owner, {f"portrait:{row.id}"}, sources)
            db.delete(row)

    def read_slot(self, scope, scene, slot):
        with self.sessions() as db:
            return self.find_slot(db, scope, scene, slot)

    def save_confirmed(self, batch: Learning, previous):
        """预览与确认之间可能有后台写入。仅在同一版本上提交本次单项变更。"""
        (signal,) = batch.signals
        scope = batch.topic if signal.scope == "topic" else 0
        with self.sessions.begin() as db:
            current = self.find_slot(
                db, scope, batch.scene, slot_for(signal.category, signal.value)
            )
            if previous is None:
                if current is not None:
                    return []
            elif not current or (current.id, current.version) != (previous.id, previous.version):
                return []
            return self.apply(db, batch, None)

    def learn(self, batch: Learning, turn_id=None):
        """直接提交已有授权的观察，原话只从归档轮次读取。"""
        with self.sessions.begin() as db:
            return self.apply(db, batch, turn_id)

    def apply(self, db, batch, turn_id):
        """与归档或消费队列共用事务，失败时来源和结果共同回滚。"""
        changed = []
        if context_epoch(db, self.owner) != batch.epoch:
            return []
        if turn_id is not None:
            turn = db.get(ChatTurn, turn_id)
            if (
                not turn
                or not turn.allow_context
                or turn.context_epoch != batch.epoch
                or db.get(ChatSession, turn.session_id).owner_id != self.owner
            ):
                return []
        if batch.topic:
            topic_for_owner(db, self.owner, batch.topic)
        revoked_core = False
        for signal in batch.signals:
            if signal.subject != "self" or signal.basis == "exception":
                continue
            if turn_id is not None and signal.evidence not in turn.question:
                continue
            if db.get(PortraitOptOut, (self.owner, signal.category)):
                continue
            scope = batch.topic if signal.scope == "topic" else 0
            if scope is None:
                continue
            slot = slot_for(signal.category, signal.value)
            row = self.find_slot(db, scope, batch.scene, slot)
            automatic = signal.basis == "request"
            if automatic and (not signal.repeatable or signal.category != "preference"):
                continue
            if row:
                if turn_id and db.scalar(
                    select(PortraitEvidence).where(
                        PortraitEvidence.entry_id == row.id, PortraitEvidence.turn_id == turn_id
                    )
                ):
                    continue
                if db.get(PortraitEvidence, (row.id, batch.interaction_id)) or row.local_only:
                    continue
                if row.basis in ("corrected", "confirmed"):
                    continue
                if row.value != signal.value:
                    if automatic and row.basis != "pending":
                        continue
                    db.execute(delete(PortraitEvidence).where(PortraitEvidence.entry_id == row.id))
                    row.value = signal.value
                    if automatic:
                        # 相反的单次观察不能帮新值凑够两份证据。
                        row.basis = "pending"
                elif automatic and row.basis == "pending":
                    row.basis = "inferred"
                if not automatic:
                    row.basis = "explicit"
                if row.core_version is not None:
                    row.core_version = None
                    revoked_core = True
                row.version += 1
                row.updated_at = utc_now()
            else:
                row = PortraitEntry(
                    id=uuid4().hex,
                    owner_id=self.owner,
                    category=signal.category,
                    slot=slot,
                    scene=batch.scene,
                    scope=scope,
                    value=signal.value,
                    version=1,
                    local_only=False,
                    basis="pending" if automatic else "explicit",
                )
                db.add(row)
            db.flush()
            db.add(
                PortraitEvidence(
                    entry_id=row.id,
                    interaction_id=batch.interaction_id,
                    origin="chat" if turn_id else "cli",
                    turn_id=turn_id,
                )
            )
            from app.memory.records import track_portrait

            track_portrait(db, row, turn_id)
            changed.append(BASIS[row.basis])
        if revoked_core:
            invalidate_context(db, self.owner)
        return changed


def forget_entry(db, owner, row):
    if row.owner_id != owner:
        raise ValueError("画像已变化。")
    sources = db.scalars(
        select(PortraitEvidence.turn_id)
        .where(PortraitEvidence.entry_id == row.id)
        .union(
            select(MemoryRecordRow.source_id).where(
                MemoryRecordRow.owner_id == owner, MemoryRecordRow.portrait_id == row.id
            )
        )
    )
    invalidate_related(db, owner, {f"portrait:{row.id}", f"record:{row.id}"}, sources)
    db.delete(row)


def remove_sources(db, owner, chat_id):
    """删会话时，失去依据的推断撤销或退回待核实，独立手动确认不受影响。"""
    ids = list(
        db.scalars(
            select(PortraitEvidence.entry_id)
            .join(ChatTurn)
            .join(ChatSession)
            .where(ChatSession.id == chat_id, ChatSession.owner_id == owner)
        )
    )
    if not ids:
        return
    db.execute(
        delete(PortraitEvidence).where(
            PortraitEvidence.entry_id.in_(ids),
            PortraitEvidence.turn_id.in_(select(ChatTurn.id).where(ChatTurn.session_id == chat_id)),
        )
    )
    for row in db.scalars(
        select(PortraitEntry).where(PortraitEntry.owner_id == owner, PortraitEntry.id.in_(ids))
    ):
        count = db.scalar(
            select(func.count())
            .select_from(PortraitEvidence)
            .where(PortraitEvidence.entry_id == row.id)
        )
        if not count:
            db.delete(row)
        elif row.basis == "inferred" and count < 2:
            row.basis = "pending"
            row.version += 1
    invalidate_context(db, owner)
