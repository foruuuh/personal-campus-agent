"""利用本轮已做的语义提取，本地按时间顺序归并可复用的协作偏好。"""

import json
from dataclasses import replace

from sqlalchemy import select

from app.db.claims import context_epoch
from app.db.models import ChatBinding, ChatSession, ChatTurn, MemoryJob
from app.db.portrait import Learning, Portrait, SCENES, STYLES
from app.memory.schemas import Observation
from app.memory.store import options


def archive(db, sessions, owner, turn, batch):
    """明确要求同步提交。可重复的偏好留给后台，队列只放枚举和证据位置。"""
    if (
        not turn.allow_context
        or batch.epoch != turn.context_epoch
        or context_epoch(db, owner) != batch.epoch
    ):
        return []
    store = Portrait(sessions, owner)
    settings = options(db, owner)
    direct, pending = [], []
    for signal in batch.signals:
        if signal.subject != "self" or signal.basis == "exception":
            continue
        if signal.basis != "request":
            direct.append(signal)
        elif (
            settings.background
            and signal.category == "preference"
            and signal.repeatable
            and signal.value in STYLES
        ):
            start = turn.question.find(signal.evidence)
            if start >= 0:
                pending.append((signal.value, signal.scope, start, start + len(signal.evidence)))
    changes = store.apply(db, replace(batch, signals=tuple(direct)), turn.id) if direct else []
    if pending and context_epoch(db, owner) == batch.epoch:
        db.add(
            MemoryJob(
                turn_id=turn.id,
                owner_id=owner,
                topic_id=batch.topic,
                scene=batch.scene,
                interaction_id=batch.interaction_id,
                signals=json.dumps(pending),
            )
        )
    return changes


def _restore(db, job, owner):
    turn = db.get(ChatTurn, job.turn_id)
    if not turn or not turn.allow_context or turn.context_epoch != context_epoch(db, owner):
        return None
    chat = db.get(ChatSession, turn.session_id)
    binding = db.get(ChatBinding, turn.session_id)
    if not chat or chat.owner_id != owner or job.scene not in SCENES:
        return None
    if (binding and binding.owner_id != owner) or (
        binding.topic_id if binding else None
    ) != job.topic_id:
        return None
    signals = []
    for value, scope, start, end in json.loads(job.signals):
        if value not in STYLES or not 0 <= start < end <= len(turn.question):
            continue
        signals.append(
            Observation(
                category="preference",
                subject="self",
                basis="request",
                evidence=turn.question[start:end],
                value=value,
                repeatable=True,
                scope=scope,
            )
        )
    return Learning(job.scene, tuple(signals), job.interaction_id, turn.context_epoch, job.topic_id)


def consolidate(sessions, owner=1):
    """同一事务检查版本、归并和删除任务。崩溃后仍可重试，既有证据不会重复计数。"""
    portrait = Portrait(sessions, owner)
    updated = 0
    with sessions.begin() as db:
        settings = options(db, owner)
        if not settings.background:
            return 0
        jobs = db.scalars(
            select(MemoryJob)
            .where(MemoryJob.owner_id == owner)
            .order_by(MemoryJob.turn_id)
            .limit(settings.batch_size)
        ).all()
        for job in jobs:
            try:
                batch = _restore(db, job, owner)
            except (ValueError, TypeError):
                batch = None
            if batch:
                updated += len(portrait.apply(db, batch, job.turn_id))
            db.delete(job)
    return updated
