"""深大公文收件箱。同步列表、读取正文和标记状态是三个独立操作。"""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from difflib import get_close_matches
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import SZUInboxSettings as Settings
from app.db.models import SZUNoticeRow as Row
from app.db.models import SZUSectionState as State
from app.db.models import utc_now

from .schemas import BoardError, NoticeDetail, NoticePreview, category_name
from .sync import NoticeBatch, fetch_batch, fill_missing

if TYPE_CHECKING:
    from .client import SZUNoticeClient

INTERVALS = (0, 15, 30, 60, 120)


@dataclass(frozen=True)
class InboxOptions:
    interval: int = 0
    personalized: bool = True
    desktop_alerts: bool = False
    last_sync: datetime | None = None
    llm_filter: bool = False


@dataclass(frozen=True)
class SyncResult:
    new_ids: tuple[str, ...]
    updated: int
    skipped_categories: tuple[str, ...]
    failures: dict[str, str]
    initial: bool = False

    @property
    def added(self) -> int:
        return len(self.new_ids)


class InboxItem(NoticePreview):
    read_at: datetime | None
    cached: bool

    @property
    def is_read(self) -> bool:
        return self.read_at is not None


def _preview(row: Row) -> NoticePreview:
    return NoticePreview.model_validate(row, from_attributes=True)


def _save_notices(db: Session, owner_id: int, batch: NoticeBatch, initial: bool) -> SyncResult:
    new_ids = []
    updated = 0
    now = utc_now()
    rows = db.scalars(
        select(Row).where(Row.owner_id == owner_id, Row.notice_id.in_(batch.items.keys()))
    )
    existing = {row.notice_id: row for row in rows}
    for key, item in batch.items.items():
        row = existing.get(key)
        if row is None:
            db.add(Row(owner_id=owner_id, first_seen_at=now, **item.model_dump(exclude={"url"})))
            new_ids.append(key)
            continue
        old = _preview(row)
        item = fill_missing(item, old)
        if item != old:
            for name, value in item.model_dump(exclude={"notice_id", "url"}).items():
                setattr(row, name, value)
            # 更正后需要重新获取详情，保留用户之前的已读状态。
            row.detail_json = None
            row.filter_key = row.interest_index = None
            updated += 1
    return SyncResult(tuple(new_ids), updated, tuple(batch.skipped), batch.failures, initial)


class NoticeInbox:
    def __init__(self, sessions: sessionmaker[Session], *, owner_id: int = 1):
        self.sessions = sessions
        self.owner_id = owner_id

    def options(self) -> InboxOptions:
        with self.sessions() as db:
            row = db.get(Settings, self.owner_id)
            if not row:
                return InboxOptions()
            stamp = row.last_sync.replace(tzinfo=UTC).astimezone() if row.last_sync else None
            return InboxOptions(row.interval, row.personalized, row.desktop_alerts, stamp, row.llm_filter)

    def configure(self, *, interval: int, personalized: bool, desktop_alerts: bool, llm_filter=False):
        if interval not in INTERVALS:
            raise ValueError("请选择支持的同步间隔。")
        values = {
            "interval": interval,
            "personalized": personalized,
            "desktop_alerts": desktop_alerts,
            "llm_filter": personalized and llm_filter,
        }
        with self.sessions.begin() as db:
            stmt = insert(Settings).values(owner_id=self.owner_id, **values)
            db.execute(stmt.on_conflict_do_update(index_elements=[Settings.owner_id], set_=values))

    def sync(
        self, client: "SZUNoticeClient", *, category: str | None = None, force: bool = False
    ) -> SyncResult:
        """只同步列表。公文与对应的栏目进度一起提交，任何写入错误都会回滚。"""
        with self.sessions() as db:
            previous = dict(
                db.execute(
                    select(State.category, State.home_signature).where(
                        State.owner_id == self.owner_id
                    )
                ).all()
            )

        batch = fetch_batch(client, previous, category=category, force=force)
        with self.sessions.begin() as db:
            settings = db.get(Settings, self.owner_id)
            initial = not settings or settings.last_sync is None
            result = _save_notices(db, self.owner_id, batch, initial)
            if category is None and not batch.failures:
                if settings is None:
                    settings = Settings(owner_id=self.owner_id)
                    db.add(settings)
                settings.last_sync = utc_now()
            for name, signature in batch.signatures.items():
                if signature != previous.get(name):
                    stmt = insert(State).values(
                        owner_id=self.owner_id, category=name, home_signature=signature
                    )
                    db.execute(
                        stmt.on_conflict_do_update(
                            index_elements=[State.owner_id, State.category],
                            set_={"home_signature": signature},
                        )
                    )
            if batch.failures:
                # 即使是强制刷新失败，也要让下一次普通同步重试这个栏目。
                db.execute(
                    delete(State).where(
                        State.owner_id == self.owner_id, State.category.in_(batch.failures.keys())
                    )
                )
        return result

    def _filters(self, category, unread_only, search, cached_only, notice_ids, start, end):
        conditions = [Row.owner_id == self.owner_id]
        if category is not None:
            conditions.append(Row.category == category_name(category))
        if unread_only:
            conditions.append(Row.read_at.is_(None))
        if cached_only:
            conditions.append(Row.detail_json.is_not(None))
        if notice_ids is not None:
            conditions.append(Row.notice_id.in_(notice_ids))
        if start:
            conditions.append(Row.listed_on >= start)
        if end:
            conditions.append(Row.listed_on <= end)
        if term := search.strip():
            conditions.append(self._contains(term))
        return conditions

    @staticmethod
    def _contains(term: str):
        return or_(
            *(
                field.contains(term, autoescape=True)
                for field in (Row.title, Row.location, Row.event_time)
            )
        )

    @staticmethod
    def _order():
        return (
            Row.listed_on.desc(),
            Row.first_seen_at.desc(),
            func.length(Row.notice_id).desc(),
            Row.notice_id.desc(),
        )

    def matching_ids(
        self, *, category=None, unread_only=False, search="", notice_ids=None, start=None, end=None
    ) -> tuple[str, ...]:
        """只冻结本次命中顺序，不为翻页加载整箱公文或正文。"""
        # 对话工具可用空格组合多个条件。收件箱的搜索与批量已读仍按原样匹配。
        stmt = (
            select(Row.notice_id)
            .where(*self._filters(category, unread_only, "", False, notice_ids, start, end))
            .where(*(self._contains(term) for term in dict.fromkeys(search.split())))
            .order_by(*self._order())
        )
        with self.sessions() as db:
            return tuple(db.scalars(stmt))

    def suggest_titles(
        self, search: str, *, category, unread_only, notice_ids, start, end
    ) -> list[str]:
        """零命中时只给出同一筛选范围的改写建议，不授予序号、引用或操作目标。"""
        stmt = (
            select(Row.title)
            .where(*self._filters(category, unread_only, "", False, notice_ids, start, end))
            .distinct()
        )
        with self.sessions() as db:
            return get_close_matches(search, db.scalars(stmt))

    def list_notices(
        self,
        *,
        category: str | None = None,
        unread_only: bool = False,
        search: str = "",
        cached_only: bool = False,
        notice_ids: tuple[str, ...] | None = None,
        start: date | None = None,
        end: date | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[InboxItem]:
        if limit < 1 or offset < 0:
            raise ValueError("条数需为正数，偏移量不能为负数。")
        stmt = (
            select(Row, Row.detail_json.is_not(None))
            .where(
                *self._filters(category, unread_only, search, cached_only, notice_ids, start, end)
            )
            .order_by(*self._order())
            .offset(offset)
            .limit(limit)
        )
        with self.sessions() as db:
            return [
                InboxItem(
                    **_preview(row).model_dump(exclude={"url"}), read_at=row.read_at, cached=cached
                )
                for row, cached in db.execute(stmt)
            ]

    def count(
        self,
        *,
        category: str | None = None,
        unread_only: bool = False,
        search: str = "",
        cached_only: bool = False,
        notice_ids: tuple[str, ...] | None = None,
        start: date | None = None,
        end: date | None = None,
    ) -> int:
        with self.sessions() as db:
            return db.scalar(
                select(func.count())
                .select_from(Row)
                .where(
                    *self._filters(
                        category, unread_only, search, cached_only, notice_ids, start, end
                    )
                )
            )

    def unread_count(self, *, category: str | None = None) -> int:
        return self.count(category=category, unread_only=True)

    def mark_read(
        self, notice_id: str | int, *, read: bool = True, expected: InboxItem | None = None
    ) -> None:
        """重复标记不会覆盖最初的阅读时间。"""
        with self.sessions.begin() as db:
            row = self._get(db, notice_id)
            if expected and (
                _preview(row) != NoticePreview.model_validate(expected.model_dump())
                or row.read_at != expected.read_at
            ):
                raise BoardError("确认期间公文已变化。")
            row.read_at = (row.read_at or utc_now()) if read else None

    def mark_all_read(
        self,
        *,
        category: str | None = None,
        search: str = "",
        cached_only: bool = False,
        notice_ids: tuple[str, ...] | None = None,
    ) -> int:
        with self.sessions.begin() as db:
            result = db.execute(
                update(Row)
                .where(*self._filters(category, True, search, cached_only, notice_ids, None, None))
                .values(read_at=utc_now())
            )
            return result.rowcount

    def _get(self, db: Session, notice_id: str | int) -> Row:
        row = db.get(Row, (self.owner_id, str(notice_id)))
        if row is None:
            raise BoardError("本地收件箱没有这条公文。")
        return row

    def cached_detail(self, notice_id: str) -> NoticeDetail | None:
        """只访问本账号的缓存，不联网、不改变阅读状态。"""
        with self.sessions() as db:
            row = db.get(Row, (self.owner_id, notice_id))
            if row and row.detail_json:
                detail = NoticeDetail.model_validate_json(row.detail_json)
                if detail.notice_id == str(notice_id):
                    return detail
        return None

    def cached_body(self, notice_id: str) -> str | None:
        detail = self.cached_detail(notice_id)
        return detail.body if detail else None

    def read_notice(
        self,
        notice_id: str | int,
        *,
        client: "SZUNoticeClient | None" = None,
        refresh: bool = False,
        mark_read: bool = True,
    ) -> NoticeDetail:
        """命中缓存时离线阅读。抓取失败不标已读，也不覆盖已缓存的正文。"""
        with self.sessions.begin() as db:
            row = self._get(db, notice_id)
            if not refresh and row.detail_json is not None:
                detail = NoticeDetail.model_validate_json(row.detail_json)
                if mark_read:
                    row.read_at = row.read_at or utc_now()
                return detail
            preview = _preview(row)

        if client is None:
            raise BoardError("需要联网读取正文，请用 --sync 登录后再打开。")
        detail = client.get_detail(preview)
        if detail.notice_id != preview.notice_id:
            raise BoardError("返回的公文编号不匹配，请重试。")

        with self.sessions.begin() as db:
            row = self._get(db, notice_id)
            if _preview(row) != preview:
                raise BoardError("列表已更新，请重新打开公文。")
            row.detail_json = detail.model_dump_json(exclude={"url", "summary"})
            if mark_read:
                row.read_at = row.read_at or utc_now()
        return detail
