"""已归档的待审资料与画像。证据只保存原问题中的字符区间，提交由调用方管理。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict
from datetime import time
from typing import TYPE_CHECKING

from sqlalchemy import delete, literal_column, select
from sqlalchemy.orm import Session, load_only

from app.db.history import ChatScope
from app.db.models import ChatSession, ChatTurn, EducationLevel, MemoryProposal
from app.db.portrait import SCENES, slot_for
from app.memory.schemas import PROFILE_FIELDS, Observation, ProfileMemory, StudyPreferences

if TYPE_CHECKING:
    from app.memory.background import Suggestion


def persist(db: Session, owner: int, item: Suggestion) -> None:
    src = item.source
    if src.turn_id is None or not src.valid(db, owner):
        return
    payload = {
        "interaction": src.interaction,
        "scope": asdict(src.scope),
        "key": list(item.key),
        "preview": item.preview,
        "previous": item.previous.isoformat() if isinstance(item.previous, time) else item.previous,
    }
    if isinstance(item.value, Observation):
        question = db.get(ChatTurn, src.turn_id).question
        start = question.find(item.value.evidence)
        if start < 0:
            return
        payload["span"] = [start, start + len(item.value.evidence)]
        payload["value"] = item.value.model_dump(mode="json", exclude={"evidence"})
    else:
        payload["value"] = item.value
    db.add(MemoryProposal(id=item.id, owner_id=owner, turn_id=src.turn_id, payload=payload))


def _decode(row: MemoryProposal, turn: ChatTurn) -> Suggestion:
    from app.memory.background import LearningSource, Suggestion

    payload = row.payload
    scope = ChatScope(**payload["scope"])
    src = LearningSource(
        payload["interaction"], turn.context_epoch, scope, turn.session_id, turn.id
    )
    key, value, previous = tuple(payload["key"]), payload["value"], payload["previous"]
    if "span" in payload:
        start, stop = payload["span"]
        if not 0 <= start < stop <= len(turn.question):
            raise ValueError("画像证据范围无效")
        value = Observation.model_validate({**value, "evidence": turn.question[start:stop]})
        expected_scope = scope.topic_id if value.scope == "topic" else 0
        if key[1] not in SCENES or key != (
            expected_scope,
            key[1],
            slot_for(value.category, value.value),
        ):
            raise ValueError("画像位置与来源不符")
        previous = tuple(previous) if previous is not None else None
    else:
        (field,) = key
        schema = ProfileMemory if field in PROFILE_FIELDS else StudyPreferences
        value = getattr(schema.model_validate({field: value}), field)
        if value is None:
            raise ValueError("建议值为空")
        if previous is not None:
            if field == "study_end":
                previous = time.fromisoformat(previous)
            elif field == "education_level":
                previous = EducationLevel(previous)
    return Suggestion(src, key, payload["preview"], value, previous, row.id)


def restore(db: Session, owner: int) -> list[Suggestion]:
    rows = db.execute(
        select(MemoryProposal, ChatTurn)
        .options(
            load_only(ChatTurn.id, ChatTurn.session_id, ChatTurn.context_epoch, ChatTurn.question)
        )
        .join(ChatTurn, MemoryProposal.turn_id == ChatTurn.id)
        .join(ChatSession, ChatTurn.session_id == ChatSession.id)
        .where(MemoryProposal.owner_id == owner, ChatSession.owner_id == owner)
        # 同轮先提议资料、后提议画像，按 SQLite 插入顺序恢复，避免随机 UUID 打乱次序。
        .order_by(ChatTurn.created_at, ChatTurn.id, literal_column("memory_proposals.rowid"))
    )
    items = []
    for row, turn in rows:
        try:
            items.append(_decode(row, turn))
        except (ValueError, TypeError, KeyError, IndexError):
            # 单条旧记录不兼容时，其他建议仍可打开。审核前由学习服务核对来源与版本。
            continue
    return items


def remove(db: Session, owner: int, items: Iterable[Suggestion] | None) -> int:
    statement = delete(MemoryProposal).where(MemoryProposal.owner_id == owner)
    if items is not None:
        ids = {item.id for item in items}
        if not ids:
            return 0
        statement = statement.where(MemoryProposal.id.in_(ids))
    return db.execute(statement).rowcount
