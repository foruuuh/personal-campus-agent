"""资料、偏好与来源共用调用方的事务。这里不保存第二份字段值或聊天原文。"""

import json
from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.db.models import (
    ChatDigest,
    ChatSession,
    ChatTurn,
    ContextEpoch,
    MemoryClaimRow,
    MemoryRevision,
    MemorySource,
    StudyPreference,
    User,
)


class SharePolicy(StrEnum):
    ASK = "ask"
    LOCAL = "local"


@dataclass(frozen=True)
class WriteSource:
    origin: str = "manual"
    id: str = field(default_factory=lambda: uuid4().hex)
    expected: dict | None = field(default=None, repr=False)
    epoch: int | None = None


@dataclass(frozen=True)
class MemoryEvidence:
    id: str
    origin: str
    version: int
    recorded_at: datetime
    session_id: str | None
    turn_id: int | None
    archived_at: datetime | None

    @property
    def role(self) -> str | None:
        return None if self.origin == "legacy" else "user"


@dataclass(frozen=True)
class MemoryClaim:
    id: str
    owner_id: int
    field: str
    only_on: date | None
    version: int
    policy: SharePolicy
    value: str | int | time = field(repr=False)
    evidence: tuple[MemoryEvidence, ...]

    @property
    def kind(self) -> Literal["profile", "preferences"]:
        return "preferences" if self.field in PREFERENCE_FIELDS else "profile"


class StaleClaim(ValueError):
    """本机显示的预览已经过期，不能继续覆盖。"""


def context_epoch(db: Session, owner: int) -> int:
    row = db.get(ContextEpoch, owner)
    return row.epoch if row else 0


def invalidate_context(db: Session, owner: int) -> None:
    db.execute(update(ChatSession).where(ChatSession.owner_id == owner).values(last_query=None))
    db.execute(
        delete(ChatDigest).where(
            ChatDigest.session_id.in_(select(ChatSession.id).where(ChatSession.owner_id == owner))
        )
    )
    _advance_epoch(db, owner)


def invalidate_related(db, owner, refs, sources, *, legacy=True):
    """遗忘时只让相关来源、引用及其可能的后续转述失效，无关会话保留。

    升级前没有依赖清单。旧问答可能读过旧资料，但不可能读过新版本才有的记录。
    全局 epoch 仍会变化，令其他窗口和在途学习丢弃旧快照。
    """
    epoch = context_epoch(db, owner)
    ids = {key for key in sources if key is not None}
    chats = select(ChatSession.id).where(ChatSession.owner_id == owner)
    current = (
        ChatTurn.session_id.in_(chats) & (ChatTurn.context_epoch == epoch) & ChatTurn.allow_context
    )
    affected = {}
    for key, chat_id, used in db.execute(
        select(ChatTurn.id, ChatTurn.session_id, ChatTurn.memory_refs)
        .where(current)
        .order_by(ChatTurn.id)
    ):
        if key in ids or (legacy and used is None) or refs.intersection(used or ()):
            affected.setdefault(chat_id, key)
    for chat_id, start in affected.items():
        db.execute(
            update(ChatTurn)
            .where(
                ChatTurn.session_id == chat_id,
                ChatTurn.id >= start,
                ChatTurn.context_epoch == epoch,
            )
            .values(allow_context=False)
        )
    db.execute(update(ChatTurn).where(current).values(context_epoch=epoch + 1))
    db.execute(delete(ChatDigest).where(ChatDigest.session_id.in_(affected.keys())))
    db.execute(
        update(ChatDigest)
        .where(ChatDigest.session_id.in_(chats), ChatDigest.epoch == epoch)
        .values(epoch=epoch + 1)
    )
    for chat in db.scalars(
        select(ChatSession).where(
            ChatSession.owner_id == owner, ChatSession.last_query.is_not(None)
        )
    ):
        try:
            saved = json.loads(chat.last_query)
        except ValueError:
            saved = None
        if chat.id in affected or not isinstance(saved, dict) or saved.get("epoch") != epoch:
            chat.last_query = None
        else:
            saved["epoch"] = epoch + 1
            chat.last_query = json.dumps(saved, ensure_ascii=False)
    _advance_epoch(db, owner)


def _advance_epoch(db, owner):
    row = db.get(ContextEpoch, owner)
    if row is None:
        db.add(ContextEpoch(owner_id=owner, epoch=1))
    else:
        row.epoch += 1
    db.flush()


def snapshot(row, fields) -> dict:
    values = {key: getattr(row, key, None) for key in fields}
    if values.get("name") == "我":
        values["name"] = None
    return values


def _scope(day: date | None) -> str:
    return day.isoformat() if day else "global"


def _remove(db: Session, owner: int, rows: list[MemoryClaimRow]) -> None:
    sources = db.scalars(
        select(MemorySource.turn_id)
        .join(MemoryRevision)
        .where(MemoryRevision.claim_id.in_([r.id for r in rows]))
    )
    invalidate_related(db, owner, {f"field:{r.field}:{r.scope}" for r in rows}, sources)
    for row in rows:
        db.delete(row)
    db.flush()
    # 同一句话还可能支持另一个字段，只清理已失去全部引用的来源。
    db.execute(
        delete(MemorySource)
        .where(
            MemorySource.owner_id == owner,
            ~select(MemoryRevision).where(MemoryRevision.source_id == MemorySource.id).exists(),
        )
        .execution_options(synchronize_session=False)
    )


def record_changes(
    db: Session,
    owner: int,
    day: date | None,
    before: dict,
    after: dict,
    source: WriteSource | None = None,
) -> None:
    source = source or WriteSource()
    if source.epoch is not None and source.epoch != context_epoch(db, owner):
        raise StaleClaim("记忆权限已变化，请重新核对。")
    if source.expected and any(before.get(k) != v for k, v in source.expected.items()):
        raise StaleClaim("资料已变化，请重新核对。")
    changed = {key for key, value in after.items() if value != before.get(key)}
    if not changed:
        return
    scope = _scope(day)
    existing = {
        row.field: row
        for row in db.scalars(
            select(MemoryClaimRow).where(
                MemoryClaimRow.owner_id == owner,
                MemoryClaimRow.scope == scope,
                MemoryClaimRow.field.in_(changed),
            )
        )
    }
    removed = [row for key, row in existing.items() if after[key] is None]
    if removed:
        _remove(db, owner, removed)
    changes = [key for key in changed if after[key] is not None]
    if not changes:
        return
    event = db.get(MemorySource, source.id)
    if event is None:
        db.add(MemorySource(id=source.id, origin=source.origin, owner_id=owner))
    elif event.owner_id != owner or event.origin != source.origin or event.archived_at is not None:
        raise StaleClaim("来源与当前操作不匹配。")
    revisions = []
    for key in changes:
        claim = existing.get(key)
        if claim is None:
            claim = MemoryClaimRow(
                id=uuid4().hex, owner_id=owner, field=key, scope=scope, version=1
            )
            db.add(claim)
        else:
            # 同轮同字段只能提交一次。数据库唯一约束也会拒绝并发的重复写入。
            if (
                db.scalar(
                    select(MemoryRevision.version).where(
                        MemoryRevision.claim_id == claim.id, MemoryRevision.source_id == source.id
                    )
                )
                is not None
            ):
                raise StaleClaim("该轮已提交过这项记忆。")
            if claim.core_version is not None:
                claim.core_version = None
                if source.origin == "chat":
                    invalidate_context(db, owner)
            claim.version += 1
        revisions.append(
            MemoryRevision(claim_id=claim.id, version=claim.version, source_id=source.id)
        )
    db.flush()
    db.add_all(revisions)
    db.flush()
    if not removed and source.origin != "chat" and any(key in existing for key in changes):
        invalidate_context(db, owner)


def list_claims(db: Session, owner: int) -> list[MemoryClaim]:
    user = db.get(User, owner)
    if user is None:
        return []
    preferences = {_scope(row.only_on): row for row in user.preferences}
    stmt = (
        select(MemoryClaimRow, MemoryRevision.version, MemorySource, ChatTurn.id, ChatSession.id)
        .join(MemoryRevision, MemoryRevision.claim_id == MemoryClaimRow.id)
        .join(MemorySource, MemorySource.id == MemoryRevision.source_id)
        .outerjoin(ChatTurn, ChatTurn.id == MemorySource.turn_id)
        .outerjoin(
            ChatSession, (ChatSession.id == ChatTurn.session_id) & (ChatSession.owner_id == owner)
        )
        .where(MemoryClaimRow.owner_id == owner, MemorySource.owner_id == owner)
        .order_by(MemoryClaimRow.scope.desc(), MemoryClaimRow.field, MemoryRevision.version.desc())
    )
    rows, history = {}, {}
    for row, version, source, turn_id, session_id in db.execute(stmt):
        rows[row.id] = row
        history.setdefault(row.id, []).append(
            MemoryEvidence(
                source.id,
                source.origin,
                version,
                source.recorded_at,
                session_id,
                turn_id if session_id else None,
                source.archived_at,
            )
        )
    result = []
    for row in rows.values():
        target = preferences.get(row.scope) if row.field in PREFERENCE_FIELDS else user
        value = getattr(target, row.field, None)
        if value is not None:
            result.append(
                MemoryClaim(
                    row.id,
                    owner,
                    row.field,
                    None if row.scope == "global" else date.fromisoformat(row.scope),
                    row.version,
                    SharePolicy(row.policy),
                    value,
                    tuple(history[row.id]),
                )
            )
    return result


PREFERENCE_FIELDS = ("study_end", "focus_minutes", "break_minutes")


def checked_claim(db: Session, owner: int, claim: MemoryClaim) -> MemoryClaimRow:
    row = db.get(MemoryClaimRow, claim.id)
    if (
        row is None
        or row.owner_id != owner
        or row.version != claim.version
        or row.policy != claim.policy
        or row.field != claim.field
        or row.scope != _scope(claim.only_on)
    ):
        raise StaleClaim("记忆已变化，请刷新后再试。")
    return row


def forget(db: Session, owner: int, claim: MemoryClaim) -> None:
    row = checked_claim(db, owner, claim)
    if row.field in PREFERENCE_FIELDS:
        pref = db.scalar(
            select(StudyPreference).where(
                StudyPreference.user_id == owner, StudyPreference.only_on == claim.only_on
            )
        )
        if pref is None:
            raise StaleClaim("该设置已移除。")
        if any(getattr(pref, key) is not None for key in PREFERENCE_FIELDS if key != row.field):
            setattr(pref, row.field, None)
        else:
            db.delete(pref)
    else:
        setattr(db.get(User, owner), row.field, "我" if row.field == "name" else None)
    _remove(db, owner, [row])


def can_share(db: Session, owner: int, fields: tuple[str, ...], day: date | None) -> bool:
    # 先按字段应用单日覆盖，再检查实际命中项。禁止回退到另一个范围来绕过限制。
    scopes = ("global", _scope(day))
    policies = {
        (r.field, r.scope): r.policy
        for r in db.scalars(
            select(MemoryClaimRow).where(
                MemoryClaimRow.owner_id == owner,
                MemoryClaimRow.field.in_(fields),
                MemoryClaimRow.scope.in_(scopes),
            )
        )
    }
    return all(
        policies.get((key, scopes[1]), policies.get((key, "global"), SharePolicy.ASK))
        == SharePolicy.ASK
        for key in fields
    )
