"""模型可用的统一记忆投影。保留既有事实、画像和来源表，不复制聊天或字段值。"""

from __future__ import annotations
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Literal

from sqlalchemy import delete, select

from app.db import claims
from app.db.models import (
    EDUCATION_LABELS,
    MemoryClaimRow,
    MemoryJob,
    MemoryOptions,
    PortraitEntry,
    PortraitEvidence,
    PortraitOptOut,
)
from app.db.portrait import display

CORE_LIMIT = 6


@dataclass(frozen=True)
class MemoryItem:
    id: str
    version: int
    kind: Literal["claim", "portrait", "fact", "episode"]
    category: str
    slot: str
    value: str = field(repr=False)
    scene: str
    scope: int
    only_on: date | None
    basis: str
    access: Literal["local", "ask", "adapt", "core"]
    updated: datetime
    sources: tuple[str, ...] = field(repr=False)

    @property
    def pinnable(self):
        return (
            self.kind in ("claim", "portrait")
            and self.access != "local"
            and not self.scope
            and not self.only_on
            and self.basis not in ("pending", "inferred")
        )


@dataclass(frozen=True)
class Options:
    background: bool = True
    interval: int = 30
    batch_size: int = 20
    auto_notes: bool = True


def options(db, owner):
    row = db.get(MemoryOptions, owner)
    return (
        Options(row.background, row.interval, row.batch_size, row.auto_notes) if row else Options()
    )


class MemoryStore:
    """所有查询绑定当前账户。局部编辑交给原来的强类型写入器。"""

    def __init__(self, sessions, owner):
        self.sessions = sessions
        self.owner = owner

    def options(self):
        with self.sessions() as db:
            return options(db, self.owner)

    def _items(self, db, *, only_core_claims=False, topic=None):
        disabled = set(
            db.scalars(select(PortraitOptOut.category).where(PortraitOptOut.owner_id == self.owner))
        )
        pins = dict(
            db.execute(
                select(MemoryClaimRow.id, MemoryClaimRow.core_version).where(
                    MemoryClaimRow.owner_id == self.owner,
                    MemoryClaimRow.core_version == MemoryClaimRow.version,
                )
            ).all()
        )
        if pins or not only_core_claims:
            for c in claims.list_claims(db, self.owner):
                if only_core_claims and c.id not in pins:
                    continue
                access = (
                    "local"
                    if c.policy == claims.SharePolicy.LOCAL
                    else "core"
                    if c.id in pins
                    else "ask"
                )
                value = c.value.strftime("%H:%M") if isinstance(c.value, time) else str(c.value)
                if c.field == "education_level":
                    value = EDUCATION_LABELS[c.value]
                yield MemoryItem(
                    c.id,
                    c.version,
                    "claim",
                    c.kind,
                    c.field,
                    value,
                    "general",
                    0,
                    c.only_on,
                    "confirmed",
                    access,
                    c.evidence[0].recorded_at,
                    tuple(e.id for e in c.evidence),
                )
        sources = {}
        entries = select(PortraitEntry).where(PortraitEntry.owner_id == self.owner)
        if only_core_claims:
            # 聊天只用有效值，来源指针在本机打开管理页面时再加载。
            entries = entries.where(
                PortraitEntry.scope.in_([0, topic or 0]), PortraitEntry.basis != "pending"
            )
        else:
            for key, ref in db.execute(
                select(PortraitEvidence.entry_id, PortraitEvidence.interaction_id)
                .join(PortraitEntry)
                .where(PortraitEntry.owner_id == self.owner)
                .order_by(PortraitEvidence.created_at.desc(), PortraitEvidence.interaction_id)
            ):
                sources.setdefault(key, []).append(ref)
        for r in db.scalars(entries):
            access = "adapt" if r.category == "preference" else "ask"
            if r.local_only or r.category in disabled or r.basis == "pending":
                access = "local"
            elif r.core_version == r.version and not r.scope and r.basis != "inferred":
                access = "core"
            yield MemoryItem(
                r.id,
                r.version,
                "portrait",
                r.category,
                r.slot,
                display(r),
                r.scene,
                r.scope,
                None,
                r.basis,
                access,
                r.updated_at,
                tuple(sources.get(r.id, ())),
            )

    def list(self):
        with self.sessions() as db:
            return sorted(self._items(db), key=lambda x: x.updated, reverse=True)

    def resolve(self, item: MemoryItem):
        """切回原有类型前重查身份、版本、权限，后续操作仍由各自事务再次核实。"""
        with self.sessions() as db:
            if item not in self._items(db):
                raise claims.StaleClaim("记忆或权限已变化，请刷新后再试。")
            if item.kind == "portrait":
                return db.get(PortraitEntry, item.id)
            return next(c for c in claims.list_claims(db, self.owner) if c.id == item.id)

    def records(self, scope, epoch):
        from app.memory.records import list_records

        with self.sessions() as db:
            if claims.context_epoch(db, self.owner) != epoch:
                return []
            return list_records(db, self.owner, active_in=scope)

    def candidates(self, topic, epoch):
        with self.sessions() as db:
            if claims.context_epoch(db, self.owner) != epoch:
                return []
            # 局部设为仅本机时，它仍覆盖同槽位的全局值，不能退回旧默认。
            from app.memory.records import list_records, project

            items = list(self._items(db, only_core_claims=True, topic=topic))
            items.extend(
                project(r)
                for r in list_records(db, self.owner, active_in=topic or 0, include_portraits=False)
            )
            shadow = {(i.scene, i.slot) for i in items if i.scope}
            return [
                i
                for i in items
                if i.access != "local" and (i.scope or (i.scene, i.slot) not in shadow)
            ]

    def core_fields(self, day, epoch):
        with self.sessions() as db:
            if claims.context_epoch(db, self.owner) != epoch:
                return set()
            records = db.scalars(
                select(MemoryClaimRow).where(
                    MemoryClaimRow.owner_id == self.owner,
                    MemoryClaimRow.scope.in_(["global", str(day)]),
                )
            ).all()
            overrides = {r.field for r in records if r.scope != "global"}
            return {
                r.field
                for r in records
                if r.scope == "global" and r.policy == "ask" and r.core_version == r.version
            } - overrides

    def configure(self, selected: list[MemoryItem], settings: Options, *, expected_epoch: int):
        """核心授权只适用于预览过的这一版本。旧界面不可把已修改的资料重新授权。"""
        if (
            len(selected) > CORE_LIMIT
            or not 5 <= settings.interval <= 3600
            or not 1 <= settings.batch_size <= 100
        ):
            raise ValueError("核心记忆最多 6 条，整理间隔 5–3600 秒，每批 1–100 条。")
        with self.sessions.begin() as db:
            if claims.context_epoch(db, self.owner) != expected_epoch:
                raise ValueError("记忆权限已变化，请重新打开。")
            known = list(self._items(db))
            if any(i not in known or not i.pinnable for i in selected):
                raise ValueError("资料已更改或不可共享，请重新打开。")
            previous = options(db, self.owner)
            db.merge(MemoryOptions(owner_id=self.owner, **vars(settings)))
            if not settings.background:
                db.execute(delete(MemoryJob).where(MemoryJob.owner_id == self.owner))
            changed = False
            for item in known:
                enable = item in selected
                if enable == (item.access == "core"):
                    continue
                row = db.get(MemoryClaimRow if item.kind == "claim" else PortraitEntry, item.id)
                row.core_version = item.version if enable else None
                changed = True
            if changed or previous.auto_notes != settings.auto_notes:
                claims.invalidate_context(db, self.owner)
