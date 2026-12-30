"""按账户保存事实、决定及其版本。正文只保留摘要，原话始终通过出处回查。"""

from dataclasses import dataclass, fields
from datetime import UTC, date, datetime
from uuid import uuid4

from sqlalchemy import delete, select

from app.db import claims
from app.db.models import (
    ChatSession,
    ChatTurn,
    MemoryRecordRow as Row,
    PortraitEntry,
    PortraitEvidence,
    PortraitOptOut,
    utc_now,
)
from app.db.portrait import CATEGORIES, slot_for
from app.memory.intent import skip_extraction


@dataclass(frozen=True, repr=False)
class Record:
    id: str
    series: str
    version: int
    kind: str
    title: str
    content: str
    status: str
    day: date | None
    updated: datetime
    local_only: bool
    scope: int
    source_id: int | None
    portrait_id: str | None = None

    @classmethod
    def from_row(cls, row):
        return cls(**{f.name: getattr(row, f.name) for f in fields(cls)})


def list_records(db, owner_id, *, active_in=None, include_portraits=True):
    stmt = select(Row).where(Row.owner_id == owner_id)
    if not include_portraits:
        stmt = stmt.where(Row.portrait_id.is_(None))
    if active_in is not None:
        if include_portraits:
            disabled = select(PortraitOptOut.category).where(PortraitOptOut.owner_id == owner_id)
            visible = select(PortraitEntry.id).where(
                PortraitEntry.owner_id == owner_id,
                ~PortraitEntry.local_only,
                PortraitEntry.category.not_in(disabled),
                PortraitEntry.basis != "pending",
                PortraitEntry.version == Row.version,
                PortraitEntry.scope == Row.scope,
            )
            stmt = stmt.where(Row.portrait_id.is_(None) | Row.portrait_id.in_(visible))
        stmt = stmt.where(Row.scope.in_([0, active_in]), Row.status == "active", ~Row.local_only)
    rows = db.scalars(stmt.order_by(Row.updated.desc(), Row.version.desc()))
    return [Record.from_row(row) for row in rows]


def project(record):
    from app.memory.store import MemoryItem

    stamp = record.updated.replace(tzinfo=UTC).astimezone().date()
    when = record.day.isoformat() if record.day else f"记录于{stamp}"
    return MemoryItem(
        record.series,
        record.version,
        record.kind,
        record.kind,
        record.series,
        f"{record.title} · {when} · {record.content}",
        "general",
        record.scope,
        None,
        "explicit",
        "local" if record.local_only else "ask",
        record.updated,
        (str(record.source_id),) if record.source_id else (),
    )


def _checked(db, owner, item, status=None):
    row = db.get(Row, item.id)
    if (
        not row
        or row.owner_id != owner
        or (status and row.status != status)
        or Record.from_row(row) != item
    ):
        raise claims.StaleClaim("记忆已变化，请刷新后再试。")
    return row


def _chain(owner, series):
    return (Row.owner_id == owner) & (Row.series == series)


def _invalidate(db, owner, series):
    sources = db.scalars(select(Row.source_id).where(_chain(owner, series)))
    claims.invalidate_related(
        db, owner, {f"record:{series}", f"portrait:{series}"}, sources, legacy=False
    )


def discard_pending(db, owner):
    db.execute(delete(Row).where(Row.owner_id == owner, Row.status == "pending"))


def forget(db, owner, item):
    row = _checked(db, owner, item, "active")
    if row.portrait_id:
        from app.db.portrait import forget_entry

        forget_entry(db, owner, _profile(db, row))
        return
    _invalidate(db, owner, item.series)
    db.execute(delete(Row).where(_chain(owner, item.series)))


def original(db, owner, item):
    row = _checked(db, owner, item)
    if row.source_id:
        return db.scalar(
            select(ChatTurn.question)
            .join(ChatSession)
            .where(ChatSession.owner_id == owner, ChatTurn.id == row.source_id)
        )
    return None


def review(db, owner, item, accept):
    row = _checked(db, owner, item, "pending")
    if not accept:
        db.delete(row)
        return
    prior = db.scalar(select(Row).where(_chain(owner, row.series), Row.status == "active"))
    if (prior.version if prior else 0) != row.version - 1:
        raise claims.StaleClaim("已有更新的记录，请重新核对。")
    if prior:
        prior.status = "past"
        db.flush()
    row.status, row.reviewed, row.updated = "active", True, utc_now()
    if row.portrait_id:
        _publish(db, row, interaction=None)


def save(
    db,
    owner,
    kind,
    title,
    content,
    *,
    day=None,
    previous=None,
    local_only=False,
    scope=0,
    source_id=None,
    pending=False,
    category=None,
    scene="general",
    interaction=None,
):
    if scope:
        from app.db.history import topic_for_owner

        topic_for_owner(db, owner, scope)
    title, content = title.strip(), content.strip()
    if (
        kind not in ("fact", "episode")
        or not 1 <= len(title) <= 80
        or not 1 <= len(content) <= 500
        or (day is not None and type(day) is not date)
    ):
        raise ValueError("请核对记忆类型、标题（1–80 字）、内容（1–500 字）和日期。")
    if not title.isprintable():
        raise ValueError("标题中不能包含换行或控制字符。")
    if not local_only and (skip_extraction(title) or skip_extraction(content)):
        raise ValueError("含凭据的信息只能保留在本机。")
    prior = _checked(db, owner, previous, "active") if previous else None
    if prior:
        scope = prior.scope
        if not pending:
            if local_only and not prior.local_only:
                _invalidate(db, owner, prior.series)
            prior.status = "past"
        # 手工修改代替未处理的提议。仅一个版本可以等待审核。
        db.execute(delete(Row).where(_chain(owner, prior.series), Row.status == "pending"))
        db.flush()
    linked = prior.portrait_id if prior else None
    if not prior and category in CATEGORIES and category != "preference":
        if db.get(PortraitOptOut, (owner, category)):
            raise ValueError("此画像维度已停用")
        if pending:
            raise ValueError("新画像请通过画像审核入口确认")
        linked = uuid4().hex
    row = Row(
        id=uuid4().hex,
        portrait_id=linked,
        series=prior.series if prior else (linked or uuid4().hex),
        owner_id=owner,
        version=prior.version + 1 if prior else 1,
        scope=scope,
        kind=kind,
        title=title,
        content=content,
        day=day,
        local_only=local_only,
        source_id=source_id,
        reviewed=source_id is None and not pending,
        status="pending" if pending else "active",
    )
    if linked and not pending:
        _publish(db, row, interaction=interaction, category=category, scene=scene)
    db.add(row)
    db.flush()
    return Record.from_row(row)


def related_versions(candidates, question):
    """复用查询排序。引用编号只在这次提取有效，模型不能指定数据库主键。"""
    from app.memory.retrieval import rank_related

    by_series = {r.series: r for r in candidates}
    ranked = rank_related((project(r) for r in candidates), question, limit=5)
    return tuple(by_series[x.id] for x in ranked)


def merge(db, owner, job, signals, known, *, automatic):
    """后台提议先校验本轮来源和目标版本。关系和摘要由模型给出。"""
    src = job.source
    if not src.turn_id:
        return ()
    changes = []
    for signal in signals:
        scope = src.scope.topic_id if signal.scope == "topic" else 0
        if scope is None or not signal.evidence.strip() or signal.evidence not in job.question:
            continue
        prior = None
        if signal.replaces:
            if signal.replaces > len(known):
                continue
            item = known[signal.replaces - 1]
            if signal.scope is None:
                scope = item.scope
            if item.scope != scope or item.local_only:
                continue
            try:
                prior = _checked(db, owner, item, "active")
            except claims.StaleClaim:
                continue
            if db.scalar(
                select(Row.id).where(_chain(owner, prior.series), Row.status == "pending")
            ):
                continue
        if db.scalar(
            select(Row.id).where(
                Row.owner_id == owner,
                Row.scope == scope,
                Row.status.in_(["active", "pending"]),
                Row.content == signal.content.strip(),
            )
        ):
            continue
        protected = prior and (
            prior.reviewed or (prior.portrait_id and _profile(db, prior).core_version is not None)
        )
        pending = not (automatic and signal.low_risk) or bool(protected)
        try:
            with db.begin_nested():
                item = save(
                    db,
                    owner,
                    signal.kind,
                    signal.title,
                    signal.content,
                    day=signal.day,
                    previous=Record.from_row(prior) if prior else None,
                    scope=scope,
                    source_id=src.turn_id,
                    pending=pending,
                    interaction=src.interaction,
                )
            changes.append(item)
        except ValueError:
            continue
    return tuple(changes)


def _profile(db, row):
    index = db.get(PortraitEntry, row.portrait_id)
    if not index or index.owner_id != row.owner_id or index.id != row.series:
        raise claims.StaleClaim("原画像已变化。")
    return index


def _publish(db, row, *, interaction, category=None, scene="general"):
    """同一事务维护“关于我”的当前值。旧来源留在历史版本，不参与推荐。"""
    if row.version > 1:
        index = _profile(db, row)
        if index.version != row.version - 1 or index.scope != row.scope:
            raise claims.StaleClaim("请刷新后再更新画像。")
        if index.core_version is not None:
            index.core_version = None
            claims.invalidate_context(db, row.owner_id)
        db.execute(delete(PortraitEvidence).where(PortraitEvidence.entry_id == index.id))
    else:
        index = PortraitEntry(
            id=row.series, owner_id=row.owner_id, category=category, scene=scene, scope=row.scope
        )
        db.add(index)
    index.value, index.version = row.content, row.version
    index.local_only = row.local_only
    index.basis = "confirmed" if row.reviewed else "explicit"
    index.updated_at = row.updated or utc_now()
    index.slot = slot_for(index.category, index.value)
    db.flush()
    db.add(
        PortraitEvidence(
            entry_id=index.id,
            interaction_id=interaction or uuid4().hex,
            turn_id=row.source_id,
            origin="chat" if row.source_id else ("cli" if interaction else "manual"),
        )
    )


def track_portrait(db, index, source_id=None):
    """本机画像编辑、旧的待审提议也延续 series。偏好是固定枚举槽位，单独处理。"""
    chain = _chain(index.owner_id, index.id)
    if index.category == "preference":
        return
    prior = db.scalar(select(Row).where(chain, Row.status == "active"))
    if prior and prior.version >= index.version:
        raise claims.StaleClaim("旧画像无法覆盖新版本。")
    if prior:
        prior.status = "past"
        db.execute(delete(Row).where(chain, Row.status == "pending"))
        db.flush()
    db.add(
        Row(
            id=uuid4().hex,
            series=index.id,
            portrait_id=index.id,
            owner_id=index.owner_id,
            version=index.version,
            scope=index.scope,
            kind="fact",
            status="active",
            title=CATEGORIES[index.category],
            content=index.value,
            updated=index.updated_at,
            local_only=index.local_only,
            reviewed=index.basis in ("confirmed", "corrected"),
            source_id=source_id,
        )
    )
    db.flush()
