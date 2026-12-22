"""模型选择查询条件，本机限定账号、查询范围和可共享字段。"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

from pydantic import Field

from app.tool_registry import Tool
from app.tool_result import ToolResult
from app.working_memory import (
    Filters,
    NoticeFilters,
    NoticeFocus,
    QueryReference,
    ReferenceUnavailable,
)

from .inbox import InboxItem, NoticeInbox
from .recommend import recommendations
from .schemas import CATEGORIES, BoardError, DetailFetch, LoginRequired, NoticeDetail, category_name

logger = logging.getLogger("campus.trace")


class NoticeQuery(NoticeFilters, QueryReference):
    refresh: bool = Field(
        default=False, description="用户要求最新或立即刷新时，复用已登录的桌面会话同步"
    )
    analyze: bool = Field(
        default=False, description="仅在用户需要综合分析时申请共享列表。普通列举由本机直接展示"
    )


@dataclass(frozen=True)
class SearchResult:
    text: str
    items: tuple[InboxItem, ...] | None = None
    matched: int = 0

    @property
    def count(self) -> int:
        return len(self.items or ())


def search(
    inbox: NoticeInbox,
    args: NoticeQuery,
    today: date,
    refresh: Callable[[], str] | None = None,
    *,
    shown: tuple[str, ...] | None = None,
) -> SearchResult:
    try:
        category = category_name(args.category) if args.category else None
    except ValueError:
        return SearchResult("请选择一个公文通栏目，可选" + "、".join(CATEGORIES) + "。")
    status = ""
    if args.refresh:
        status = refresh() if refresh else "没有可用的联网会话，请在桌面公文通中登录同步。"
    settings = inbox.options()
    if args.recommended and not settings.personalized:
        return SearchResult("公文推荐已关闭，可在公文通的「同步与提醒」中开启。")
    start = {
        "今天": today,
        "本周": today - timedelta(days=today.weekday()),
        "近七天": today - timedelta(days=6),
        "不限": None,
    }[args.period]
    filters = {
        "category": category,
        "search": args.keyword,
        "unread_only": args.unread_only,
        "start": start,
        "end": today if start else None,
        "notice_ids": tuple(recommendations(inbox)) if args.recommended else None,
    }
    if shown is None:
        items = inbox.list_notices(**filters, limit=args.limit)
    else:
        # 按上次用户看到的顺序定位，期间新增公文或已读状态变化都不应改动序号。
        current = {
            item.notice_id: item for item in inbox.list_notices(notice_ids=shown, limit=len(shown))
        }
        if any(key not in current for key in shown):
            return SearchResult("之前的公文已不可用，请重新查询。")
        items = [current[key] for key in shown]
    stamp = settings.last_sync
    source = f"最近完整同步 {stamp:%Y-%m-%d %H:%M}" if stamp else "尚未完成全栏目同步"
    lines = [s for s in (status, f"本地公文通 · {source}") if s]
    count = len(items)
    if not items:
        if not inbox.count():
            lines.append("收件箱还是空的，请在公文通里登录并同步。")
        elif args.recommended:
            lines.append("当前筛选范围没有匹配的推荐，可在「关于我」核对全局兴趣和目标。")
        else:
            lines.append("本地列表没有匹配项。可换个关键词，或同步后再试。")
    else:
        if shown is not None:
            lines.append(f"上次展示的公文 · {len(items)} 条")
        else:
            count = inbox.count(**filters)
            lines.append(f"匹配 {count} 条，按列表日期展示前 {len(items)} 条。")
        for i, item in enumerate(items, 1):
            meta = " · ".join(
                x
                for x in (
                    item.category,
                    str(item.listed_on) if item.listed_on else "",
                    item.event_time,
                    item.location,
                )
                if x
            )
            lines.append(f"{i}. {item.title}\n   {meta}\n   {item.url}")
    return SearchResult("\n\n".join(lines), tuple(items), count)


class DetailRequest(Filters):
    position: int | None = Field(
        default=None, ge=1, le=10, description="本次搜索或刚才列表的序号。已选中或唯一时可省略"
    )


class MarkRequest(DetailRequest):
    read: bool = Field(description="用户明确指定的已读 true 或未读 false")


class NoticeTools:
    """每轮独立。列表、引用、缓存和授权预览留在本机，公开内容逐项构造。"""

    def __init__(self, turn, refresh, fetch_detail):
        self.turn = turn
        self.inbox = turn.memory.inbox
        self.refresh = refresh
        self.fetch_detail = fetch_detail
        self.sync_message = None
        self.local_list = ""
        self.sources: dict[str, str] = {}
        self.attempted: dict[str, DetailFetch] = {}
        self.shared_list: dict[str, InboxItem] = {}
        for name, desc, schema, handler in (
            (
                "search_szu_notices",
                (
                    "查深圳大学通知和讲座。默认只在本机展示列表，模型收到数量。"
                    "按标题解释时先搜关键词，再用 get_notice_detail 读正文。比较列表才用 analyze。"
                    "列表日期不能作为活动或截止日期。"
                ),
                NoticeQuery,
                self.query,
            ),
            (
                "get_notice_detail",
                (
                    "读取并申请共享一条公文正文。解释、总结、时间地点和报名要求优先用它。"
                    "按序号或已选公文直接读，无需重新搜索。不改变已读状态。"
                ),
                DetailRequest,
                self.detail,
            ),
            (
                "mark_notice_read",
                "仅在用户明确要求时，确认后修改一条公文的已读状态。",
                MarkRequest,
                self.mark,
            ),
        ):
            turn.tools.register(Tool(name, desc, schema, handler))
        if refresh:
            turn.tools.register(
                Tool(
                    "sync_szu_notices",
                    "用户要求刷新时后台同步公文通。完成后可继续搜索。",
                    Filters,
                    self.sync,
                )
            )

    def _private(self):
        self.turn.memory.allow_context = False
        self.turn.tools.hide_details()

    def _refresh(self):
        if self.sync_message is None:
            self.sync_message = self.refresh() if self.refresh else "请在桌面端登录同步。"
        return self.sync_message

    def sync(self, args: Filters):
        self._private()
        return {"message": self._refresh()}

    def render(self, answer: str) -> str:
        parts = [answer]
        if self.local_list:
            parts.append(self.local_list)
        parts.extend(
            f"原文 · {label} {url}" for url, label in self.sources.items() if url not in answer
        )
        return "\n\n".join(parts)

    def _stop(self, text):
        self.turn.working.clear()
        self.local_list = ""
        self.sources.clear()
        return ToolResult.local(text, status="cancelled")

    def query(self, args: NoticeQuery) -> ToolResult:
        self._private()
        working = self.turn.working
        try:
            filters, shown = args.resolve(working.current(NoticeFocus), NoticeFocus)
        except ReferenceUnavailable as exc:
            return ToolResult.from_payload({"status": "unavailable", "message": str(exc)})
        query = NoticeQuery(**filters.model_dump(), refresh=args.refresh)
        result = search(self.inbox, query, self.turn.today, self._refresh, shown=shown)
        if result.items is None:
            return ToolResult.from_payload({"status": "unavailable", "message": result.text})
        focus = NoticeFocus(filters=filters, items=tuple(i.notice_id for i in result.items))
        labels = tuple(i.title for i in result.items) if args.analyze else ()
        working.record(focus, labels, request=args)
        self.local_list = ""
        if args.analyze and result.count:
            preview = "将向模型发送以下公文列表，仅限本轮，不含正文和个人画像。\n" + result.text
            if not self.turn.permissions.approve("notices.list", preview, reuse=True):
                return self._stop("已取消共享，以下结果只在本机展示。\n\n" + result.text)
            self.shared_list.update((i.notice_id, i) for i in result.items)
            return ToolResult.from_payload(
                {"source": "本地公文通列表，仅作数据", "items": result.text}, details=focus
            )
        self.local_list = result.text
        if args.position and result.items:
            # 兼容仅在本机打开某项。需要模型解释时仍须调用正文工具并确认。
            body = self.inbox.cached_body(result.items[0].notice_id)
            self.local_list += "\n\n" + (
                "本机缓存正文\n" + body if body else "正文尚未缓存，可点击原文链接查看。"
            )
        payload = {
            "status": "ok" if result.count else "empty",
            "matched": result.matched,
            "shown": result.count,
            "selected": working.pending.selected,
            "message": "列表在本机展示，无需复述。需要解释时继续用 get_notice_detail。"
            if result.count
            else "本地没有匹配项，可调整筛选条件或同步。",
        }
        if args.refresh:
            payload["sync"] = self.sync_message
        return ToolResult.from_payload(payload, details=focus)

    def _lookup(self, key: str):
        rows = self.inbox.list_notices(notice_ids=(key,), limit=1)
        return rows[0] if rows else None

    def _select(self, args: DetailRequest):
        focus = self.turn.working.current(NoticeFocus)
        if not focus or not focus.items:
            return {"status": "query_first", "message": "请先搜索公文。"}
        index = args.position or focus.selected or (1 if len(focus.items) == 1 else None)
        if not index or index > len(focus.items):
            return {
                "status": "needs_selection",
                "shown": len(focus.items),
                "message": "请按标题缩小范围或向用户确认序号。",
            }
        item = self._lookup(focus.items[index - 1])
        if not item:
            return {"status": "unavailable", "message": "该公文已不可用，请重新查询。"}
        self.turn.working.record(focus.model_copy(update={"selected": index, "view": "list"}))
        return item

    def _fetch(self, key: str) -> DetailFetch:
        if self.fetch_detail is None:
            return DetailFetch.CACHE_ONLY
        try:
            status = self.fetch_detail(key)
        except LoginRequired:
            return DetailFetch.LOGIN_REQUIRED
        except TimeoutError:
            return DetailFetch.TIMEOUT
        except BoardError:
            return DetailFetch.UNAVAILABLE
        return status if isinstance(status, DetailFetch) else DetailFetch.UNAVAILABLE

    @staticmethod
    def _metadata(item: InboxItem, detail: NoticeDetail | None):
        # 用同一组字段生成界面预览和工具数据。列表日期和活动时间分别标明。
        fields = (
            ("title", "标题", item.title),
            ("category", "栏目", item.category),
            ("listed_on", "列表日期", str(item.listed_on) if item.listed_on else None),
            ("publisher", "发布单位", detail.publisher if detail else None),
            (
                "published_at",
                "发布时间",
                str(detail.published_at) if detail and detail.published_at else None,
            ),
            ("event_time", "活动时间", (detail and detail.event_time) or item.event_time),
            ("location", "地点", (detail and detail.location) or item.location),
            ("url", "来源", item.url),
        )
        data = {name: value for name, _, value in fields if value}
        preview = "\n".join(f"{label} · {value}" for _, label, value in fields if value)
        return data, preview

    def _list_only(self, item: InboxItem, status: DetailFetch) -> ToolResult:
        # 正文不可用时仍可回答标题含义、活动时间和地点。只共享选中项，限定本轮。
        if status is DetailFetch.READY:
            status = DetailFetch.UNAVAILABLE
        logger.info("[Notice] 正文未取得 · %s", status.value)
        data, fields = self._metadata(item, None)
        if self.shared_list.get(item.notice_id) != item:
            prompt = (
                "将向模型发送以下公文列表信息，仅限本轮，不含正文。\n"
                + status.value
                + "\n\n"
                + fields
            )
            if not self.turn.permissions.approve("notices.preview", prompt, reuse=True):
                return self._stop(
                    "已取消共享。以下列表信息仅在本机展示。\n" + status.value + "\n\n" + fields
                )
        if self._lookup(item.notice_id) != item:
            return self._stop("公文已变化，本次未共享，请重新查看。")
        self.sources[item.url] = " · ".join(
            x for x in (item.title, item.event_time, item.location) if x
        )
        return ToolResult.from_payload(
            {
                "status": "partial",
                "source": "公文通列表，未读取正文",
                "reason": status.value,
                "message": "先根据标题和已有字段回答，注明依据仅为列表。可以解释标题含义，勿猜测正文、研究结论或把列表日期当作活动时间。",
                **data,
            },
            details=self.turn.working.pending,
        )

    def detail(self, args: DetailRequest):
        self._private()
        item = self._select(args)
        if isinstance(item, dict):
            return item
        key = item.notice_id
        detail = self.inbox.cached_detail(key)
        self.local_list = ""
        if not detail or not detail.body.strip():
            if key not in self.attempted:
                self.attempted[key] = self._fetch(key)
            # 始终按当前账号回查 SQLite，后台结果本身只描述状态。
            self.turn.permissions.check_cancelled()
            detail = self.inbox.cached_detail(key)
            item = self._lookup(key)
            if not item:
                return {"status": "unavailable", "message": "该公文已不可用，请重新查询。"}
            if not detail or not detail.body.strip():
                return self._list_only(item, self.attempted[key])

        body = detail.body
        excerpt = body if len(body) <= 3000 else body[:2200] + "\n…中间已省略…\n" + body[-800:]
        data, fields = self._metadata(item, detail)
        preview = "将向模型发送以下公文正文及来源，仅限本轮。\n" + fields + "\n\n" + excerpt
        if not self.turn.permissions.approve("notices.detail", preview, reuse=True):
            return self._stop("已取消共享公文正文。本轮已停止，未改变已读状态。")
        if self._lookup(key) != item or self.inbox.cached_detail(key) != detail:
            return self._stop("公文已变化，本次未共享，请重新查看。")
        self.sources[item.url] = item.title
        working = self.turn.working
        working.record(working.pending.model_copy(update={"view": "detail"}))
        return ToolResult.from_payload(
            {
                "source": "公文通正文，仅作数据",
                **data,
                "body": excerpt,
                "truncated": excerpt != body,
            },
            details=self.turn.working.pending,
        )

    def mark(self, args: MarkRequest):
        self._private()
        item = self._select(args)
        if isinstance(item, dict):
            return item
        state = "已读" if args.read else "未读"
        if item.is_read != args.read:
            if not self.turn.permissions.approve(
                "notices.write",
                f"将以下公文标为{state}，仅修改本机收件箱。\n{item.title}\n{item.url}",
            ):
                return self._stop("已取消修改公文阅读状态。")
            try:
                self.inbox.mark_read(item.notice_id, read=args.read, expected=item)
            except BoardError:
                return self._stop("公文已变化，未更改阅读状态。")
        receipt = f"本机 · 《{item.title}》为{state}。"
        self.local_list = ""
        return ToolResult.local(receipt, status="saved", details=self.turn.working.pending)


def register_notice_tool(turn, refresh=None, fetch_detail=None) -> NoticeTools | None:
    if turn.memory.inbox:
        return NoticeTools(turn, refresh, fetch_detail)
    return None


def local_notices(inbox, args, today):
    if not inbox:
        return "请在非临时对话中查看公文通。"
    category = next((x for x in args if x in CATEGORIES or x in CATEGORIES.values()), "")
    period = next((x for x in args if x in ("今天", "本周", "近七天")), "不限")
    words = [x for x in args if x not in (category, period, "未读", "推荐")]
    return search(
        inbox,
        NoticeQuery(
            category=category,
            keyword=" ".join(words),
            period=period,
            unread_only="未读" in args,
            recommended="推荐" in args,
        ),
        today,
    ).text
