"""按首页各栏目的内容变化决定要补抓哪些列表。网络请求期间不占用数据库。"""

from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING

from .schemas import CATEGORIES, BoardError, LoginRequired, NoticePreview, category_name

if TYPE_CHECKING:
    from .client import SZUNoticeClient


@dataclass
class NoticeBatch:
    items: dict[str, NoticePreview] = field(default_factory=dict)
    signatures: dict[str, str] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)

    def add(self, items: list[NoticePreview]) -> None:
        for item in items:
            # 首页优先。同一编号的栏目行可以补充首页缺少的日期和活动信息。
            previous = self.items.get(item.notice_id)
            if previous:
                item = fill_missing(previous, item)
            self.items[item.notice_id] = item


def fill_missing(item: NoticePreview, fallback: NoticePreview) -> NoticePreview:
    return item.model_copy(
        update={
            name: getattr(fallback, name)
            for name in ("listed_on", "event_time", "location")
            if getattr(item, name) is None
        }
    )


def _signature(items: list[NoticePreview]) -> str:
    # 置顶顺序变化不必重抓。比对完整列表字段，避免只看最大编号漏掉补发或更正。
    rows = sorted(item.model_dump_json(exclude={"url"}) for item in items)
    return sha256("\n".join(rows).encode()).hexdigest()


def fetch_batch(
    client: "SZUNoticeClient",
    previous: dict[str, str],
    *,
    category: str | None = None,
    force: bool = False,
) -> NoticeBatch:
    batch = NoticeBatch()
    if category is not None:
        # 没有看过首页时，不能据此推进首页同步进度。
        batch.add(client.get_notices(category_name(category)))
        return batch

    home = client.get_latest(limit=200)
    pending = {}
    for name in CATEGORIES:
        items = [item for item in home if item.category == name]
        signature = _signature(items)
        if not force and previous.get(name) == signature:
            batch.skipped.append(name)
            continue
        batch.add(items)
        pending[name] = signature

    for name, signature in pending.items():
        try:
            batch.add(client.get_notices(name))
        except LoginRequired:
            # 登录失效时不提交本批内容和进度。
            raise
        except BoardError as exc:
            batch.failures[name] = str(exc)
        else:
            batch.signatures[name] = signature
    return batch
