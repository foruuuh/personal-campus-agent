"""一次对话的查询上下文。筛选值和有序引用只在本机使用，绝不回放工具原文。"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError

from app.campus.szu.sports.evidence import venue_previews
from app.campus.szu.sports.models import SportsQuery
from app.db.history import ChatScope
from app.db.tasks import Priority, TaskDraft
from app.runtime.events import SportsPreview
from app.runtime.view_snapshot import TASK_PREVIEW_LIMIT, TaskRef, ViewSnapshot, numbered_order

if TYPE_CHECKING:
    from app.runtime.state import RunState


@dataclass(frozen=True)
class TaskEdit:
    """尚未确认的表单值。编辑到一半时，标题甚至可能还是空的。"""

    title: str
    due: str | None
    priority: Priority
    checked: bool


@dataclass(frozen=True)
class PausedTasks:
    """仅在当前会话的内存中保留，绝不写入 SavedQuery 或模型消息。"""

    drafts: tuple[TaskDraft, ...]
    edits: tuple[TaskEdit, ...] = ()


@dataclass(frozen=True)
class PendingSave:
    data: TaskDraft  # 使用绝对日期，隔天恢复不重新解释「明天」
    previous: TaskRef | None


@dataclass(frozen=True)
class PendingDelete:
    targets: tuple[TaskRef, ...]


@dataclass(frozen=True)
class PendingSelection:
    """每个目标对应一组候选。批量操作补全歧义时不丢掉已定位的对象。"""

    groups: tuple[tuple[TaskRef, ...], ...]
    patch: dict | None  # None 表示删除，否则保留用户要求修改的字段

    @property
    def unresolved(self) -> int:
        return next(i for i, group in enumerate(self.groups) if len(group) > 1)


# 只存在会话内存里，不随 SavedQuery 归档，也不代表授权。
type PendingAction = PausedTasks | PendingSave | PendingDelete | PendingSelection


class Filters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class TaskFilters(Filters):
    title: str = Field(default="", max_length=100, description="任务标题关键词，不确定时留空")
    topic: str = Field(default="", max_length=40, description="主聊天可限定已有专题名称")
    include_closed: bool = False
    period: Literal["全部", "今天", "本周", "逾期"] = Field(
        default="全部", description="今天或本周内到期，含逾期。逾期仅指今天之前到期且未完成"
    )


class NoticeFilters(Filters):
    category: str = Field(
        default="", max_length=10, description="教务、科研、行政、学工、讲座、生活，留空查所有栏目"
    )
    keyword: str = Field(
        default="",
        max_length=60,
        description="标题、活动时间或地点的关键词，空格分隔表示需同时包含。无关键词留空",
    )
    period: Literal["不限", "今天", "本周", "近七天"] = Field(
        default="不限", description="仅按列表日期筛选，不代表活动日期"
    )
    unread_only: bool = False
    recommended: bool = Field(default=False, description="用户要求为我推荐或与我的方向相关时开启")
    limit: int = Field(default=5, ge=1, description="本次展示条数。用户指定数量时照填，不是序号")


class QueryFocus(Filters):
    # 点开一项后，指代「它」和「刚才列表的第几项」需要同时可用。
    selected: int | None = Field(default=None, ge=1)


class TaskFocus(QueryFocus):
    tool: Literal["list_tasks"] = "list_tasks"
    filters: TaskFilters
    # SavedQuery 旧格式使用 items，仍按原顺序恢复。
    snapshot: ViewSnapshot = Field(validation_alias=AliasChoices("snapshot", "items"))
    operation: Literal["list", "add", "update", "delete"] = "list"
    last_changed: TaskRef | None = None  # 近期改动可能不在上次清单中
    # 查询目的由模型给出，只用于衔接对话，不表示已执行、已授权或已进入确认流程。
    purpose: Literal["read", "delete", "update"] | None = None  # 本机快捷清单无模型调用
    interrupted: bool = False

    @property
    def items(self) -> tuple[TaskRef, ...]:
        return self.snapshot.items

    @property
    def displayed(self) -> tuple[TaskRef, ...]:
        # 点击单条后 items 仍保留整张表供按序号追问，但本轮只展示了这一条。
        if self.selected:
            return self.items[self.selected - 1 : self.selected]
        return self.items

    @property
    def can_resume(self) -> bool:
        return (
            self.operation == "list"
            and self.purpose is not None
            and bool(self.displayed)
            and not self.interrupted
        )

    def summary(self) -> str:
        if self.operation == "add":
            return f"已确认新增 {len(self.items)} 项，已写入待办。现在可以直接修改已有任务。"
        if self.operation == "update":
            return "刚刚已修改一项待办。可以按名称继续修改其他任务，原清单顺序保持不变。"
        if self.operation == "delete":
            return f"已将 {len(self.items)} 项待办移至已取消。"
        goal = {"delete": "准备删除", "update": "准备修改"}.get(self.purpose, "查看")
        count = len(self.displayed)
        objects = f"本机可定位 {count} 项" if count else "未能定位可引用的条目"
        return f"上轮待办查询（{goal}，范围为{self.filters.period}），{objects}。尚未执行变更。"


class NoticeFocus(QueryFocus):
    tool: Literal["search_szu_notices"] = "search_szu_notices"
    filters: NoticeFilters
    items: tuple[str, ...]  # 当前页展示顺序，分析回复可能只展示部分或重新排序
    view: Literal["list", "detail"] = "list"
    matches: tuple[str, ...] | None = None  # 完整命中序列，仅存本机。旧会话只有 items
    offset: int = Field(default=0, ge=0)
    end: int | None = Field(default=None, ge=0)
    interrupted: bool = False

    @property
    def cursor(self) -> int:
        return self.end if self.end is not None else self.offset + len(self.items)

    @property
    def total(self) -> int:
        return len(self.matches) if self.matches is not None else len(self.items)

    @property
    def remaining(self) -> int:
        return max(0, self.total - self.cursor)

    @property
    def can_resume(self) -> bool:
        return bool(self.remaining) and not self.interrupted

    def key_at(self, position: int) -> str | None:
        """序号从 1 开始。当前页优先用用户看到的顺序，不能猜未能核对的编号。"""
        if self.offset < position <= self.cursor:
            index = position - self.offset - 1
            return self.items[index] if index < len(self.items) else None
        if self.matches and 1 <= position <= len(self.matches):
            return self.matches[position - 1]
        return None

    def summary(self) -> str:
        if self.matches is None:
            return f"上次公文列表展示了 {len(self.items)} 条，可用 mode=next 续查。"
        return (
            f"公文通匹配 {self.total} 条，已翻至第 {self.cursor} 条，后面还有 {self.remaining} 条。"
            if self.total
            else "上次公文通查询没有匹配项。"
        )


Focus = TaskFocus | NoticeFocus


HistoryTopic = Literal["tasks", "notices", "shuttle", "sports", "guides"]


class ShuttleFocus(Filters):
    """上次成功定位的查询条件。距离、车辆和提醒的有效性都要实时核实。"""

    campus: Literal["粤海", "丽湖"]
    origin: str = Field(max_length=64)
    destination: str = Field(max_length=64)
    direction: Literal["顺时针", "逆时针", ""]


class NoticeRead(Filters):
    """只有已读取的公文编号可随会话归档，正文和共享许可不进快照。"""

    turn: int = Field(ge=1)
    keys: tuple[str, ...]


class TopicMemory(Filters):
    """只保存引用。序号按同会话允许回放的问答计数，不含被拒绝的原话。"""

    turns: dict[HistoryTopic, tuple[int, ...]] = Field(default_factory=dict)
    sports: SportsQuery | None = None
    # 已展示场馆卡片的筛选条件。序号与正文、工具调用顺序相互独立。
    sports_cards: tuple[SportsQuery, ...] = ()
    shuttle: ShuttleFocus | None = None
    marked_notice: str | None = None
    notice_list_turn: int | None = Field(default=None, ge=1)

    notice_reads: tuple[NoticeRead, ...] = ()

    def index(self, touched: set[HistoryTopic], number: int, notice_ids=()):
        for key in touched:
            self.turns[key] = (*self.turns.get(key, ())[-3:], number)

        if "notices" in touched:
            reads = [
                r for r in self.notice_reads if r.turn in self.turns["notices"] and r.turn != number
            ]
            if notice_ids:
                reads.append(NoticeRead(turn=number, keys=tuple(dict.fromkeys(notice_ids))))
            self.notice_reads = tuple(reads)

    def notice_keys(self, selected: set[int]) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                key for r in reversed(self.notice_reads) if r.turn in selected for key in r.keys
            )
        )

    def select(self, context, topics, terms, *, recent, standalone=False):
        """先按调用方选定的话题缩小范围，再检索同名对象和列表来源。"""
        last = context.digest.covered + len(context)
        available = {k: ns for k, ns in self.turns.items() if ns and k in topics}
        by_number = {i for ns in available.values() for i in ns}
        selected = set()
        for term in terms:
            for n in sorted(by_number, reverse=True):
                if not context.digest.covered < n <= last:
                    continue
                pair = context.history[n - context.digest.covered - 1]
                if any(term.casefold() in text.casefold() for text in (pair.question, pair.answer)):
                    selected.add(n)
                    break
        if standalone:
            # 独立问题只补同名对象和紧邻的同领域记录，避免把无关话题带回来。
            if any(last in available.get(k, ()) for k in topics):
                selected.add(last)
        elif not terms:
            for ns in available.values():
                selected.update(ns[-1:] if recent else ns)
        matched = {k for k, ns in available.items() if selected.intersection(ns)}
        if "notices" in matched and self.notice_list_turn and not standalone:
            # 序号的意义来自原列表，最近一次只打开过其中一条时仍保留列表。
            selected.add(self.notice_list_turn)
        # 空集合表示无匹配。None 在短期记忆中代表不筛选，不能用作未命中结果。
        return tuple(dict.fromkeys(topics)), selected


class SavedQuery(Filters):
    """随当前会话覆盖写入。只恢复同一权限版本、同一会话范围的引用。"""

    epoch: int
    scope: ChatScope
    focus: Focus | None = Field(default=None, discriminator="tool")
    topics: TopicMemory = Field(default_factory=TopicMemory)
    related: Focus | None = None

    @classmethod
    def restore(cls, raw: str | None, scope: ChatScope, epoch: int) -> "SavedQuery | None":
        if not raw:
            return None
        try:
            saved = cls.model_validate_json(raw)
        except ValidationError:
            return None
        if saved.scope == scope and saved.epoch == epoch:
            return saved
        return None


class ReferenceUnavailable(ValueError):
    """没有可延续的同类查询，或无法可靠地还原展示顺序。"""


class QueryReference(Filters):
    mode: Literal["new", "refine", "shown"] = Field(
        default="new",
        description="新问题用 new。沿用上一轮查询并改个别条件用 refine，只填变化项。"
        "查看或比较刚展示的对象用 shown，不重新排序。",
    )
    position: int | None = Field(
        default=None, ge=1, description="用户指定上次展示的第几项时填写，从 1 开始，隐含 shown"
    )

    def resolve(self, previous: Focus | None, kind: type[TaskFocus] | type[NoticeFocus]):
        """只继承白名单内的筛选条件。显式空串或 false 表示取消条件。"""
        schema = TaskFilters if kind is TaskFocus else NoticeFilters
        changes = self.model_dump(include=set(schema.model_fields), exclude_unset=True)
        if self.mode == "new" and self.position is None:
            return schema(**changes), None
        if not isinstance(previous, kind):
            raise ReferenceUnavailable("上一次没有可延续的同类查询，请明确要查的范围。")
        if self.mode == "refine" and self.position is None:
            return schema(**{**previous.filters.model_dump(), **changes}), None
        items = previous.items
        position = self.position or previous.selected
        if not items and position is None:
            # 旧查询为空，或模型改写了标题无法核对顺序。只允许按原条件重查。
            return previous.filters, None
        if position is not None and position > len(items):
            raise ReferenceUnavailable("无法定位上次展示的这一项，请重新列出结果或指定名称。")
        if position is not None:
            items = (items[position - 1],)
        return previous.filters, items


@dataclass
class WorkingMemory:
    """每轮独立暂存，只有回复成功才提交。授权、正文和模型回答都不在快照中。"""

    previous: Focus | None
    related: Focus | None = None
    topics: TopicMemory = field(default_factory=TopicMemory)
    touched: set[HistoryTopic] = field(default_factory=set)
    pending: Focus | None = None
    secondary: Focus | None = None
    secondary_labels: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    task_preview: bool = False
    _hidden_task_card: bool = False
    # 只在此轮暂存实际授权展示的查询行。不能据此执行本轮的序号操作。
    _task_queries: list[tuple[TaskFocus, tuple[str, ...]]] = field(default_factory=list, repr=False)
    recalled_notices: tuple[str, ...] = ()
    opened_notices: list[str] = field(default_factory=list)
    deferred: bool = False  # 本轮刚展示了待办选择或暂缓了操作

    def current(self, kind: type[TaskFocus] | type[NoticeFocus]) -> Focus | None:
        # 同一轮搜索结果优先；跨工具追问仍可找回另一类引用。
        for focus in (
            (self.pending, self.secondary) if self.pending else (self.previous, self.related)
        ):
            if isinstance(focus, kind):
                return focus
        return None

    def shown_tasks(self) -> TaskFocus | None:
        """用户的序号指向上次展示，不能被本轮内部重查改变。"""
        return next((f for f in (self.previous, self.related) if isinstance(f, TaskFocus)), None)

    def bind_presentation(self, run: "RunState") -> None:
        """在整轮成功后才替换上轮序号。只记查什么，不记价格、余量或任何操作授权。"""
        if self.task_preview and run.presentation is not None:
            self._hidden_task_card = not any(b.kind == "tasks" for b in run.presentation.blocks)
            self.task_preview = not self._hidden_task_card
        if "sports" not in self.touched:
            return
        previews = venue_previews(run.executions).values()
        shown = [
            preview
            for block in (run.presentation.blocks if run.presentation else ())
            for preview in block.previews
            if isinstance(preview, SportsPreview)
        ]
        # 一项无法对应证据就不绑定序号，避免跳过它后错位。
        self.topics.sports_cards = ()
        if shown and all(p in previews for p in shown):
            self.topics.sports_cards = tuple(
                SportsQuery(
                    campus=p.campus,
                    sport=p.sport,
                    day=p.day,
                    mode=p.mode,
                    time_range=p.time_range or None,
                )
                for p in shown
            )
        if len(self.topics.sports_cards) == 1:
            self.topics.sports = self.topics.sports_cards[0]
        elif len(previews) > 1:
            # 单项可直接沿用；比较过多个项目时，最后一次调用并不代表用户选中了它。
            self.topics.sports = None

    def clear(self):
        self.topics = TopicMemory()
        self.touched.clear()
        self.recalled_notices = ()
        self.opened_notices.clear()
        self.previous = self.related = self.pending = self.secondary = None
        self.labels = self.secondary_labels = ()
        self.task_preview = False
        self._hidden_task_card = False
        self._task_queries.clear()

    def record(
        self,
        focus: Focus | None,
        labels: tuple[str, ...] = (),
        *,
        request: QueryReference | None = None,
    ):
        if focus is None:
            self.clear()
            return
        self.touched.add("tasks" if isinstance(focus, TaskFocus) else "notices")
        if isinstance(focus, TaskFocus):
            if request and focus.operation == "list" and len(focus.items) == len(labels):
                # 先保存本次查询真正返回的行。按旧序号点开一条时，下面会恢复旧表的其他行。
                self._task_queries.append((focus, labels))
            else:
                # 写入回执或本机重选会取代此前的查询结果。
                self._task_queries.clear()
        previous = self.current(type(focus))
        if (
            isinstance(focus, TaskFocus)
            and request
            and (request.position is not None or request.mode == "shown")
        ):
            previous = self.shown_tasks()
        if isinstance(focus, TaskFocus) and previous and focus.operation == "list":
            focus = focus.model_copy(update={"last_changed": previous.last_changed})
        if isinstance(focus, TaskFocus) and focus.operation == "add" and len(focus.items) == 1:
            focus = focus.model_copy(update={"last_changed": focus.items[0]})
        other = self.current(TaskFocus if isinstance(focus, NoticeFocus) else NoticeFocus)
        if other is not self.secondary:
            self.secondary_labels = self.labels if other is self.pending else ()
            self.secondary = other
        if previous and request:
            position = request.position or (previous.selected if request.mode == "shown" else None)
            if position and len(focus.items) == 1:
                items = list(previous.items)
                items[position - 1] = focus.items[0]
                replacement = (
                    {"snapshot": ViewSnapshot(tuple(items))}
                    if isinstance(focus, TaskFocus)
                    else {"items": tuple(items)}
                )
                focus = focus.model_copy(update={**replacement, "selected": position})
                labels = ()
        # 本地渲染的顺序已确定。模型编排的多项结果等最终答案返回后再核对。
        self.pending, self.labels = focus, labels

    def record_change(self, updated: TaskRef) -> TaskFocus:
        """更新已展示清单中的版本和选中项，不用一条写入回执替换整张清单。"""
        current = self.current(TaskFocus)
        previous = current if current and current.operation == "update" else self.shown_tasks()
        items = list(previous.items) if previous and previous.items else [updated]
        selected = None
        for index, (key, _) in enumerate(items):
            if key == updated[0]:
                items[index] = updated
                selected = index + 1
                break
        changed = TaskFocus(
            filters=previous.filters if previous and previous.items else TaskFilters(),
            snapshot=ViewSnapshot(tuple(items)),
            selected=selected,
            last_changed=updated,
            operation="update",
        )
        self.record(changed)
        return changed

    def finish(self, answer: str) -> Focus | None:
        self.secondary = self._ordered(self.secondary, self.secondary_labels, answer)
        return self._ordered(self.pending, self.labels, answer)

    def _ordered(self, focus, labels, answer):
        if isinstance(focus, TaskFocus) and len(self._task_queries) > 1:
            batches = [zip(f.items, names, strict=True) for f, names in self._task_queries]
            view = ViewSnapshot.bind_queries(answer, batches)
            # 分开查的几项不能继承最后一项的标题筛选、选中序号或独有的操作意图。
            filters = {
                key: value
                for key, value in focus.filters.model_dump(exclude_defaults=True).items()
                if all(getattr(f.filters, key) == value for f, _ in self._task_queries)
            }
            purposes = {f.purpose for f, _ in self._task_queries}
            return focus.model_copy(
                update={
                    "snapshot": view,
                    "selected": None,
                    "filters": TaskFilters(**filters),
                    "purpose": focus.purpose if len(purposes) == 1 else "read",
                }
            )
        if focus is None or not labels:
            return focus
        if isinstance(focus, TaskFocus):
            view = focus.snapshot.bind(
                answer,
                labels,
                preview_limit=TASK_PREVIEW_LIMIT if self.task_preview else 0,
                structured_only=self._hidden_task_card,
            )
            return focus.model_copy(update={"snapshot": view})
        if len(focus.items) <= 1:
            return focus
        order = numbered_order(answer, labels, offset=focus.offset)
        return focus.model_copy(update={"items": tuple(focus.items[i] for i in order)})

    def instruction(self, tools, *, include_related=True, topics=()) -> str:
        hints = []
        if (not topics or "sports" in topics) and tools.is_available("query_sports_venues"):
            if self.topics.sports_cards:
                hints.append(
                    f"上次场馆卡片共 {len(self.topics.sports_cards)} 项，"
                    "按卡片顺序用 query_sports_venues(position=序号) 重新核实。"
                )
            if self.topics.sports:
                hints.append("场馆可用 query_sports_venues(previous=true) 沿用条件并重新核实余量。")
        if ("shuttle" in topics or (not topics and self.topics.shuttle)) and tools.is_available(
            "get_shuttle_location"
        ):
            if self.topics.shuttle:
                hints.append("上次路线可用 get_shuttle_location(previous=true) 刷新。")
            if tools.is_available("get_shuttle_watch"):
                hints.append("最近路线与当前提醒相互独立。可用 get_shuttle_watch 核对提醒。")
        for focus in (self.previous, self.related if include_related or topics else None):
            if topics and ("tasks" if isinstance(focus, TaskFocus) else "notices") not in topics:
                continue
            if not focus or not tools.is_available(focus.tool):
                continue
            domain = "任务" if isinstance(focus, TaskFocus) else "深圳大学公文通"
            fields = "、".join(focus.filters.model_dump(exclude_defaults=True, exclude={"period"}))
            selected = f"，已选第 {focus.selected} 项" if focus.selected else ""
            if isinstance(focus, NoticeFocus) and focus.view == "detail":
                selected += "，已读过正文，可用 get_notice_detail 核对细节"
            priority = "最近" if not hints else "关联"
            if isinstance(focus, TaskFocus):
                if focus.last_changed:
                    hints.append("最近变更可用 save_task(recent=true) 引用。")
                event = {
                    "list": "查过待办",
                    "add": "已确认添加待办，已入库",
                    "update": "已修改待办，保留原清单顺序",
                    "delete": "已删除待办，引用指向已取消项",
                }[focus.operation]
                if focus.interrupted:
                    event = "早先的待办清单仍可定位"
                hints.append(
                    f"{priority} · {event}，时间范围为{focus.filters.period}，"
                    f"已展示 {len(focus.items)} 项可引用。按名称用 target_title，按原序号用 position。"
                )
                if focus is self.previous and focus.operation == "list" and focus.displayed:
                    if focus.purpose == "delete":
                        hints.append(
                            '此前提出删除，尚未执行。用户继续该操作时可用 delete_tasks(targets="shown") 预览。'
                        )
                    elif focus.purpose == "update":
                        hints.append("当时准备修改，尚未变更。")
                    elif focus.interrupted:
                        hints.append("原清单的顺序已保留，可供追问时定位。")
                continue
            if self.topics.marked_notice:
                hints.append("最近标记过的公文可用 get_notice_detail(marked=true) 读取。")
            hints.append(
                f"{priority} · 查过{domain}，时间范围为{focus.filters.period}，筛选字段为{fields or '无'}，"
                f"{focus.summary()}本页可引用 {len(focus.items)} 项{selected}（{focus.tool}）。"
                "续页可用 mode=next，余下全部用 remaining，单条沿用原序号。"
            )
        if not hints:
            return ""
        return (
            ("\n【相关操作】" if topics else "\n【历史操作】")
            + "".join(hints)
            + (
                "对照原列表用 mode=shown，调整条件用 mode=refine 传变化项。"
                if not topics or "tasks" in topics or "notices" in topics
                else ""
            )
            + "仅供相关追问参考。"
        )
