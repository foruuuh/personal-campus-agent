"""主聊天与专题的任务工具。模型只能提议，授权、范围、版本和回执都由本机决定。"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.json_schema import SkipJsonSchema

from app.db.history import History
from app.db.tasks import (
    PRIORITY,
    Priority,
    Status,
    Task,
    TaskBoard,
    TaskConflict,
    TaskDraft,
    deadline,
    describe,
    title_key,
)
from app.memory.tools import MemoryTurn
from app.tool_registry import Tool
from app.events import TaskLine, TaskPreview
from app.tool_result import ToolResult
from app.working_memory import (
    PausedTasks,
    PendingAction,
    PendingDelete,
    PendingSave,
    PendingSelection,
    QueryReference,
    ReferenceUnavailable,
    TaskFilters,
    TaskFocus,
    TaskRef,
    WorkingMemory,
    numbered_order,
)

logger = logging.getLogger("campus.trace")


def _find_tasks(board: TaskBoard, today: date, filters: TaskFilters) -> list[Task]:
    tasks = [
        t
        for t in board.tasks(include_closed=filters.include_closed)
        if (not filters.topic or t.topic == filters.topic)
        and filters.title.casefold() in t.data.title.casefold()
    ]
    if filters.period in ("今天", "本周"):
        end = today if filters.period == "今天" else today + timedelta(days=6 - today.weekday())
        tasks = [t for t in tasks if t.data.due and t.data.due[:10] <= end.isoformat()]
    elif filters.period == "逾期":
        tasks = [t for t in tasks if t.overdue(today)]
    return tasks


def _task_focus(filters: TaskFilters, tasks: list[Task]) -> TaskFocus:
    return TaskFocus(filters=filters, items=tuple(_ref(t) for t in tasks))


def _ref(task: Task) -> TaskRef:
    return task.id, task.version


def _due_label(task: Task, today: date) -> str:
    """按本次查询的本地日期标注截止时间，保留原有的日期或分钟精度。"""
    due = task.data.due
    if not due:
        return "未设置"
    day = date.fromisoformat(due[:10])
    relative = {-1: "昨天", 0: "今天", 1: "明天"}.get((day - today).days)
    weekday = "周" + "一二三四五六日"[day.weekday()]
    label = f"{relative or weekday} {due}"
    return label + " · 已逾期" if task.overdue(today) else label


def _short_title_match(short: str, title: str) -> bool:
    # 允许省略标题中间一段（如「还书」和「还图书馆的书」）。仍须唯一匹配和预览。
    return any(
        title.startswith(short[:i]) and title.endswith(short[i:]) for i in range(1, len(short))
    )


def task_list(
    board: TaskBoard, today: date, period: str = "全部", *, working: WorkingMemory | None = None
) -> str:
    filters = (
        TaskFilters(include_closed=True) if period == "含已完成" else TaskFilters(period=period)
    )
    tasks = _find_tasks(board, today, filters)
    if working is not None:
        working.record(_task_focus(filters, tasks))
    heading = {
        "逾期": "已逾期任务",
        "今天": "今天到期及逾期",
        "本周": "本周内到期及逾期",
        "全部": "未完成任务",
        "含已完成": "全部任务",
    }[period]
    lines = [f"{heading} · {len(tasks)} 项 · 截至 {today}"]
    for t in tasks:
        detail = describe(t.data, t.topic, due_label=_due_label(t, today))
        lines.append(f"#{t.id} · 版本 {t.version}\n{detail}")
    if not tasks:
        lines.append("当前范围内没有符合条件的已确认任务。")
    return "\n\n".join(lines)


def quick_list(question: str) -> str | None:
    # 仅为常用清单提供无网络的快捷入口。开放式规划和变更仍交给模型判断。
    text = "".join(question.split()).rstrip("？?。")
    if text in (
        "我的任务",
        "我有哪些任务",
        "我的待办",
        "我有哪些待办",
        "查看任务",
        "我还有什么任务",
    ):
        return "全部"
    for prefix in ("本周", "这周", "今天"):
        if text.removeprefix("我") in {
            prefix + suffix
            for suffix in (
                "有什么任务",
                "有哪些任务",
                "有什么待办",
                "有哪些待办",
                "待办",
            )
        }:
            return "今天" if prefix == "今天" else "本周"
    return None


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Query(TaskFilters, QueryReference):
    # 新模型请求显式描述查询目的，旧工具调用和离线回放仍可省略。
    model_config = ConfigDict(json_schema_extra={"required": ["purpose"]})

    purpose: Literal["read", "locate", "delete", "update"] = Field(
        default="read",
        description="填写用户最终目标。先看清单、等用户回复再删也填 delete，准备修改填 update，"
        "单纯查看或分析用 read。仅定位用 locate，优先直接用变更工具。",
    )


class Lookup(Input):
    task_id: int = Field(gt=0, le=2**63 - 1)


class Source(Lookup):
    version: int = Field(gt=0, le=2**63 - 1, description="本轮已查询的版本号")


class NewTodo(Input):
    title: str = Field(
        min_length=1, max_length=100, description="简明的单项待办标题，不含日期和优先级"
    )
    due: str | None = Field(
        default=None,
        description="YYYY-MM-DD、明天、周五等，可加 HH:MM。仅日期为全天，没说日期留空，勿猜具体时间。",
    )
    priority: Priority = Field(
        default="medium", description="高 high、中 medium、低 low。未指定时用 medium。"
    )


class TaskWrite(Input):
    # 兼容旧调用方。工具不再向模型索取引文，任务来源由本机归档关联。
    evidence: SkipJsonSchema[str | None] = Field(default=None, exclude=True)


class TaskProposal(TaskWrite):
    tasks: list[NewTodo] = Field(
        min_length=1, max_length=20, description="按用户提及顺序一次列出所有要新建的待办"
    )
    topic: str | None = Field(default=None, max_length=40, description="仅在用户指定已有专题时填写")


@dataclass(frozen=True)
class TaskReview:
    drafts: tuple[TaskDraft, ...]
    topic: str | None
    existing: frozenset[str]
    paused: PausedTasks | None = None


type ReviewTasks = Callable[[TaskReview], tuple[TaskDraft, ...] | PausedTasks | None]


class TaskTarget(Input):
    target_title: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="优先逐字使用用户提到的完整原任务标题，勿缩短成多项共有的词",
    )
    task_id: int | None = Field(
        default=None,
        gt=0,
        le=2**63 - 1,
        description="仅在已知真实任务编号时填写，列表序号用 position",
    )
    position: int | None = Field(
        default=None, ge=1, description="仅用户说了序号时用，从 1 开始。点名时用 target_title"
    )
    recent: bool = Field(
        default=False,
        description="仅用代词指向刚改的那一项时用 true。若用户说了名称则用 target_title",
    )
    topic: str | None = Field(default=None, max_length=40, description="用户指定的已有专题名称")


class DeleteTasks(Input):
    targets: Annotated[list[TaskTarget], Field(min_length=1)] | Literal["overdue", "shown"] = Field(
        description="按逾期条件删除传 overdue。承接刚才展示的整组传 shown，仅限原对象。"
        "指定个别任务则传数组，逐项给标题、序号或已知编号。",
    )
    overdue_days: int | None = Field(
        default=None,
        ge=1,
        description="仅配合 overdue。逾期 N 天传 N，按本地日历精确匹配。全部逾期省略。条数不填这里。",
    )


class Change(TaskWrite, TaskTarget):
    title: str | None = Field(
        default=None, min_length=1, max_length=100, description="新建或改名后的标题"
    )
    due: str | None = Field(
        default=None,
        description="YYYY-MM-DD、周五、下周一等，可加空格和 HH:MM。不猜时间，清除用空字符串",
    )
    status: Status | None = None
    priority: Priority | None = None
    progress: str | None = Field(
        default=None, max_length=300, description="简短的已知进展，不含私下讨论和原话"
    )
    dependency: str | None = Field(
        default=None, max_length=160, description="明确的前置事项或阻塞条件"
    )


class TaskTurn:
    def __init__(self, turn: MemoryTurn, question: str, review_tasks: ReviewTasks | None = None):
        self.review_tasks = review_tasks
        self.turn = turn
        self.board = turn.memory.board
        self.question = question
        self.tools = turn.tools
        self.visible: dict[tuple[int, int], Task] = {}
        self.current: dict[int, Task] = {}
        self.raw_used = False
        if review_tasks:
            self.tools.register(
                Tool(
                    "propose_tasks",
                    "仅用于首次新建，合并所有新事项为一张卡。可承接上文。已有任务改期用 save_task，恢复用 reopen_task_draft。"
                    "单纯询问、举例、他人安排不创建待办。不拆成多个调用，不在聊天里再问是否保存。",
                    TaskProposal,
                    self._guard(self.propose),
                    changes_state=True,
                )
            )
        pending = turn.memory.pending_action
        if isinstance(pending, PendingSelection):
            self.tools.register(
                Tool(
                    "resolve_task_target",
                    "用户补充了上次有歧义的待办。传这次指定的标题片段或候选序号，"
                    "本机会接续原操作、保留其他目标和变更字段，展示一次确认。",
                    TaskTarget,
                    self._guard(self.resolve_target),
                    changes_state=True,
                )
            )
        elif pending and (review_tasks or not isinstance(pending, PausedTasks)):
            self.tools.register(
                Tool(
                    "reopen_task_draft",
                    "用户反悔、误取消或要继续时，直接恢复最近一次未提交的新增、修改或删除预览。"
                    "保留本机编辑和选择。无需参数，不查历史，不重新生成，仍由用户确认。",
                    Input,
                    self._guard(self.reopen),
                    changes_state=True,
                )
            )
        for name, description, schema, handler in (
            (
                "list_tasks",
                "读取当前待办、进展、截止时间和逾期天数。due 只有日期表示未指定几点。查最新清单用 new，比较刚才展示的对象用 shown。",
                Query,
                self.list_tasks,
            ),
            (
                "task_history",
                "仅当用户要查已提交的历史版本时使用。没有取消的草稿或未完成操作。",
                Lookup,
                self.history,
            ),
            (
                "read_task_source",
                "需要逐字追溯聊天来源时，读取指定任务版本的用户原话。跨会话时本机单独确认。",
                Source,
                self.source,
            ),
            (
                "delete_tasks",
                (
                    '删除待办，移至已取消，可恢复。逾期 N 天用 targets="overdue" 并填 overdue_days=N。'
                    "其他条件先用 list_tasks 核对，子集传目标数组，不扩大为全部。本机一次预览确认。"
                ),
                DeleteTasks,
                self.delete,
            ),
            (
                "save_task",
                "改期、改名、改优先级或状态直接用本工具。完整原名用 target_title，序号用 position，不必知道 ID。只填变化字段。"
                "本机定位后确认一次，无需先查清单。删除用 delete_tasks。"
                + (
                    "新建待办用 propose_tasks。"
                    if review_tasks
                    else "新建时只需提供标题和已知字段。"
                ),
                Change,
                self.save,
            ),
        ):
            self.tools.register(
                Tool(
                    name,
                    description,
                    schema,
                    self._guard(handler),
                    changes_state=handler in (self.save, self.delete),
                )
            )

    def remember_options(self, answer):
        """兼容旧版由模型列出完成候选的对话，和工具消歧共用同一个待处理操作。"""
        if (
            self.tools.local_reply
            or self.raw_used
            or len(self.current) < 2
            or not self.turn.use_history
        ):
            return
        if not re.search(r"标.{0,6}完成|设.{0,6}完成|勾掉|打勾|标.{0,4}已交", self.question):
            return
        tasks = [t for t in self.current.values() if t.active]
        order = numbered_order(answer, tuple(t.data.title for t in tasks))
        if order and len(order) > 1:
            options = tuple(_ref(tasks[i]) for i in order)
            self.turn.memory.pending_action = PendingSelection((options,), {"status": "done"})
            self.turn.working.deferred = True

    def resolve_choice(self):
        """仅明确的纯序号回应可走离线快捷入口，其他表达交给模型。"""
        if not self.turn.memory.pending_is_latest:
            # 旧的待办候选不能抢先消费其他话题中的序号。
            return None
        match = re.fullmatch(
            r"(?:选|选择|就是)?第?([一二两三四五六七八九]|[0-9]{1,2})(?:个|项|条)?[。！!]?",
            "".join(self.question.split()),
        )
        if not match:
            return None
        self.turn.use_local_data()
        number = match[1].replace("两", "二")
        index = int(number) if number.isdigit() else " 一二三四五六七八九".index(number)
        if index < 1:
            return "编号不在上一轮的选项里，请重新指定任务。"
        result = self.tools.dispatch(
            "resolve_task_target", TaskTarget(position=index).model_dump_json(exclude_unset=True)
        )
        return result.local_reply or "未修改任务，请重新核对。"

    def _guard(self, handler):
        def call(args):
            self.turn.use_local_data()
            return handler(args)

        return call

    def instruction(self, *, include_pending=True):
        scope = "主聊天，可查询所有专题" if self.board.scope.main else "专题聊天，仅能查询当前专题"
        text = f"当前是{scope}。待办按用户原条件筛选，截止和逾期以本轮 list_tasks 的 due_label、overdue_days 为准。"
        if self.review_tasks and self.tools.is_available("propose_tasks"):
            text += "待办新增用 propose_tasks，修改用 save_task。"
        pending = self.turn.memory.pending_action
        if not include_pending or not self.turn.use_history:
            return text
        if pending and not self.turn.memory.pending_is_latest:
            if self.turn.working.previous is None and self.tools.is_available("reopen_task_draft"):
                text += "若用户主动恢复旧预览，可用 reopen_task_draft。"
            return text
        if isinstance(pending, PendingSelection) and self.tools.is_available("resolve_task_target"):
            verb = "删除" if pending.patch is None else "修改"
            text += f"上次{verb}待办有多项匹配。用户补充目标后可用 resolve_task_target 续办。"
        elif isinstance(
            pending, (PausedTasks, PendingSave, PendingDelete)
        ) and self.tools.is_available("reopen_task_draft"):
            if isinstance(pending, PausedTasks):
                action = f"新增 {len(pending.drafts)} 项"
            elif isinstance(pending, PendingDelete):
                action = f"删除 {len(pending.targets)} 项"
            else:
                action = "修改 1 项" if pending.previous else "新增 1 项"
            text += f"刚取消的待办预览（{action}）未提交。用户主动要求继续时，可用 reopen_task_draft 恢复原稿和编辑。"
        return text

    def observation(self) -> str | None:
        """在可回放的旧聊天之后补上本地事件，绝不插入标题、具体字段或原话。"""
        if not self.turn.use_history:
            return None
        pending = self.turn.memory.pending_action if self.turn.memory.pending_is_latest else None
        if isinstance(pending, PendingSelection) and self.tools.is_available("resolve_task_target"):
            verb = "删除" if pending.patch is None else "修改"
            return f"刚才你要{verb}待办，我找到了多个候选。你想{verb}哪一项？"
        if pending and self.tools.is_available("reopen_task_draft"):
            return "本机保留了之前取消的待办预览，未写入。你可以继续原操作，重新打开这张预览。"
        focus = self.turn.working.previous
        if not isinstance(focus, TaskFocus):
            return None
        return focus.summary()

    def _stop(self, reply: str) -> ToolResult:
        if self.turn.memory.personal_mode and self.turn.memory.allow_context:
            # 一项任务未命中或用户取消预览，不应抹掉其他工具留下的引用。
            self.turn.working.touched.add("tasks")
        else:
            self.turn.working.record(None)
        return ToolResult.local(reply, status="cancelled")

    def _share(
        self,
        items: list[Task],
        *,
        focus: TaskFocus | None = None,
        changed: bool = False,
        has_older: bool | None = None,
    ) -> ToolResult:
        new = [t for t in items if (t.id, t.version) not in self.visible]
        if new:
            rendered = "\n\n".join(
                f"#{t.id} · 版本 {t.version} · {t.recorded} · "
                f"{'聊天确认' if t.origin == 'chat' else '本机编辑'}\n{describe(t.data, t.topic)}"
                for t in new
            )
            if (
                not self.turn.permissions.approve(
                    "tasks.read", "将向模型发送已确认任务，仅限本轮，不含聊天原话。\n" + rendered
                )
                or self.turn.memory.context_epoch() != self.turn.epoch
            ):
                return self._stop("未获授权共享任务，本轮已停止查询。可在「正在做」中本机查看。")
            self.visible.update({(t.id, t.version): t for t in new})
            logger.info("[Tasks] 本轮已授权 %d 条结构化记录", len(new))
        today = self.turn.today
        rows = []
        for index, task in enumerate(items):
            row = task.public()
            # 清单逐项重算。版本记录按版本倒序，只有第一项代表当前状态。
            if focus is not None or index == 0:
                days = task.overdue_days(today)
                row.update(due_label=_due_label(task, today), overdue=days > 0, overdue_days=days)
            rows.append(row)
        payload = {"status": "ok" if items else "empty", "today": today.isoformat(), "tasks": rows}
        if changed:
            payload["changed"] = "任务已有更新，请按本次查询的最新状态回答。"
        if has_older is not None:
            payload["has_older"] = has_older
        preview = None
        if focus is not None and focus.purpose == "read":
            preview = TaskPreview(
                tuple(
                    TaskLine(t.id, t.version, t.data.title, t.data.due, t.data.priority)
                    for t in items
                    if t.active
                )
            )
        return ToolResult.from_payload(
            payload, details=focus, item_count=len(items), preview=preview
        )

    def list_tasks(self, args: Query):
        if args.purpose == "locate":
            if not self.turn.memory.personal_mode:
                return {
                    "status": "local_lookup",
                    "message": "直接调用 save_task 或 delete_tasks，本机定位并预览。删除全部逾期用 targets=overdue。",
                }
            args = args.model_copy(update={"purpose": "read"})
        if args.mode == "shown" and args.position is None:
            # 新的筛选条件不应被上一次选中项的 ID 覆盖。
            previous = self.turn.working.current(TaskFocus)
            changes = args.model_dump(include=set(TaskFilters.model_fields), exclude_unset=True)
            if changes and (
                not previous or any(getattr(previous.filters, k) != v for k, v in changes.items())
            ):
                args = args.model_copy(update={"mode": "refine" if previous else "new"})
        try:
            filters, shown = args.resolve(self.turn.working.current(TaskFocus), TaskFocus)
        except ReferenceUnavailable as exc:
            if self.turn.memory.personal_mode and args.position is None:
                # 让模型按用户当前目标重新查询，不把失效的引用当成空清单或删除范围。
                return ToolResult.from_payload(
                    {
                        "status": "reference_unavailable",
                        "message": "上次清单引用不可用。查看当前待办可用 mode=new 重新查，不要猜旧序号或变更目标。",
                    }
                )
            if self.turn.memory.personal_mode:
                return {"status": "reference_unavailable", "message": str(exc)}
            return self._stop(str(exc))
        changed = False
        if shown is None:
            tasks = _find_tasks(self.board, self.turn.today, filters)
        else:
            # 只在当前账号和专题中按原顺序回查。任务状态或时间可能已被用户修改。
            current = {t.id: t for t in self.board.tasks(include_closed=True)}
            if any(key not in current for key, _ in shown):
                return {"status": "unavailable", "message": "上次的任务已不可用，请重新查询。"}
            tasks = [current[key] for key, _ in shown]
            changed = any(current[key].version != version for key, version in shown)
        if len(tasks) > 20:
            return {"status": "narrow_query", "message": "结果超过 20 项，请限定任务标题或专题。"}
        focus = TaskFocus(filters=filters, items=tuple(map(_ref, tasks)), purpose=args.purpose)
        result = self._share(tasks, focus=focus, changed=changed)
        if not result.terminate:
            self.current.update({t.id: t for t in tasks})
            self.turn.working.record(focus, tuple(t.data.title for t in tasks), request=args)
        return result

    def history(self, args):
        if args.task_id not in self.current:
            return {"status": "query_first"}
        history = self.board.revisions(args.task_id)
        return self._share(history[:12], has_older=len(history) > 12)

    def source(self, args):
        task = self.visible.get((args.task_id, args.version))
        if not task or self.raw_used:
            return {"status": "unavailable"}
        self.raw_used = True
        requested = False

        def ask_for_source(prompt):
            nonlocal requested
            requested = True
            # 这一次批准的原话和可能引用它的回复都不跨轮复用。
            self.turn.memory.allow_context = False
            return self.turn.permissions.approve("tasks.source", prompt)

        memory = self.turn.memory
        try:
            text = self.board.read_source(
                task,
                ask_for_source,
                for_model=True,
                current_chat=memory.context.chat_id if memory.personal_mode else None,
            )
        except LookupError:
            if not requested and self.turn.permissions.current():
                return {
                    "status": "unavailable",
                    "message": "该版本没有可用原话，已有结构化记录仍有效。请结合已查询字段回答。",
                }
            return self._stop("来源或授权已变化，本轮已停止。")
        self.turn.working.record(None)
        self.tools.restrict_to()
        if text is None:
            return self._stop("本次未获准查看原话。已确认的任务和进展仍然保留。")
        logger.info("[Tasks] 本轮获准查看一条任务来源")
        return {"status": "ok", "role": "user", "quote": text}

    def _topic_for_new(self, name: str | None) -> int | None:
        if not name:
            return self.board.scope.topic_id
        if not self.board.scope.main:
            if name != self.board.topic_name(self.board.scope.topic_id):
                raise TaskConflict("不能从当前专题跨专题添加任务。")
            return self.board.scope.topic_id
        for topic in History(self.board.sessions, owner_id=self.board.owner).topics():
            if topic.name == name:
                return topic.id
        raise LookupError("请用户先创建专题。")

    def propose(self, args: TaskProposal):
        try:
            topic_id = self._topic_for_new(args.topic)
            drafts = tuple(
                TaskDraft(
                    title=d.title,
                    priority=d.priority,
                    topic_id=topic_id,
                    due=deadline(d.due, self.turn.today) if d.due else None,
                )
                for d in args.tasks
            )
        except TaskConflict:
            return {"status": "wrong_topic"}
        except LookupError:
            return {"status": "unknown_topic", "message": "请用户先创建专题。"}
        except (ValueError, OverflowError):
            return {
                "status": "invalid",
                "message": "请核对标题和截止时间。只传有依据的有效日期及时间。",
            }
        paused = self.turn.memory.paused_tasks
        if paused and self.turn.use_history and drafts == paused.drafts:
            # 相同提议不能覆盖用户在本机编辑的表单。
            return self._review(paused.drafts, paused)
        return self._review(drafts)

    def _defer(self, pending: PendingAction, reply: str):
        if not self.turn.use_history or not self.turn.permissions.current():
            return self._stop(reply)
        self.turn.memory.pending_action = pending
        self.turn.working.deferred = True
        if not isinstance(pending, PendingSelection):
            # 暂缓本次写入不应改变此前展示的清单顺序或关联公文。
            previous = self.turn.working.previous
            if previous is not None:
                if isinstance(previous, TaskFocus):
                    # 拒绝本次预览以后不能把先前的查询再描述为等待执行的变更。
                    previous = previous.model_copy(update={"purpose": None})
                self.turn.working.record(previous)
                return ToolResult.local(reply, status="cancelled")
        return self._stop(reply)

    def _restore(self, refs: tuple[TaskRef, ...]) -> list[Task]:
        current = {_ref(t): t for t in self.board.tasks(include_closed=True)}
        if any(ref not in current for ref in refs):
            raise ReferenceUnavailable("待办或版本已变化，原操作已失效，请重新核对。")
        return [current[ref] for ref in refs]

    def reopen(self, _args: Input):
        pending = self.turn.memory.pending_action
        if not self.turn.use_history or not pending or isinstance(pending, PendingSelection):
            return {"status": "unavailable", "message": "当前会话没有可恢复的待办预览。"}
        if isinstance(pending, PausedTasks):
            return self._review(pending.drafts, pending)
        try:
            if isinstance(pending, PendingDelete):
                return self._preview_delete(self._restore(pending.targets))
            previous = self._restore((pending.previous,))[0] if pending.previous else None
            return self._preview_save(pending.data, previous)
        except ReferenceUnavailable as exc:
            self.turn.memory.pending_action = None
            return self._stop(str(exc))

    def _review(self, drafts: tuple[TaskDraft, ...], paused: PausedTasks | None = None):
        if not self.review_tasks:
            return self._stop("当前无法显示待办卡片。")
        topic_id = drafts[0].topic_id
        try:
            topic = self.board.topic_name(topic_id)
        except ValueError:
            return self._stop("原专题已不可用，本次未添加待办。")
        existing = frozenset(
            title_key(t.data.title) for t in self.board.tasks() if t.data.topic_id == topic_id
        )
        if not paused and all(title_key(d.title) in existing for d in drafts):
            # 无可新增项，不显示无法提交的卡片。由模型决定是否继续变更。
            return {
                "status": "exists",
                "message": "没有可新增项。若要调整时间或属性，请按用户点名的原任务调用 save_task，传 target_title 与变化字段。",
            }
        review = TaskReview(drafts, topic, existing, paused)
        # 暂存不是授权。只在实际打开过卡片且会话仍然有效时保留表单。
        deferred = None

        def decide():
            nonlocal deferred
            choice = self.review_tasks(review)
            if isinstance(choice, PausedTasks):
                deferred = choice
                return None
            if not choice:
                deferred = paused or PausedTasks(drafts)
                return None
            return choice

        selected = self.turn.permissions.review("tasks.write", decide)
        if not self.turn.permissions.current():
            return self._stop("会话或授权已变化，本次未添加待办。")
        if not selected:
            if deferred and self.turn.use_history:
                return self._defer(deferred, "暂未添加待办。草稿暂存于当前会话，退出应用后清除。")
            return self._stop("暂未添加待办。")
        if len(selected) > len(drafts) or any(
            d.topic_id != topic_id or d.status != "todo" or d.dependency or d.progress
            for d in selected
        ):
            return self._stop("待办信息已变化，请重新核对。")
        try:
            saved = self.board.add_confirmed(
                selected, interaction_id=self.turn.interaction_id, epoch=self.turn.epoch
            )
        except TaskConflict as exc:
            return self._stop(f"本次未添加。{exc}")
        self.turn.memory.pending_action = None
        focus = TaskFocus(filters=TaskFilters(), items=tuple(map(_ref, saved)), operation="add")
        self.turn.working.record(focus)
        lines = [f"本机已添加任务 {len(saved)} 项，已加入「正在做」。"]
        lines.extend(
            f"{i}. {t.data.title} · {t.data.due or '未设日期'} · {PRIORITY[t.data.priority]}"
            for i, t in enumerate(saved, 1)
        )
        receipt = "\n".join(lines)
        return ToolResult.local(receipt, status="saved", details=focus, committed=True)

    def _candidates(
        self, target: TaskTarget, tasks: list[Task], *, choosing: bool = False
    ) -> list[Task]:
        """只在当前账号及会话范围内定位。模型无需读取清单，用户在变更预览核对目标。"""
        candidates = tasks
        if target.topic:
            candidates = [t for t in candidates if t.topic == target.topic]
        if target.recent:
            focus = self.turn.working.current(TaskFocus)
            if choosing or not focus or not focus.last_changed:
                raise ReferenceUnavailable("当前没有可引用的上次修改，请指定待办标题。")
            candidates = [t for t in candidates if _ref(t) == focus.last_changed]
        if target.position is not None:
            focus = self.turn.working.current(TaskFocus)
            refs = tuple(map(_ref, tasks)) if choosing else (focus.items if focus else ())
            if target.position > len(refs):
                raise ReferenceUnavailable("找不到对应的清单序号，请指定待办标题。")
            candidates = [t for t in candidates if _ref(t) == refs[target.position - 1]]
        if target.task_id is not None:
            candidates = [t for t in candidates if t.id == target.task_id]
        if target.target_title:
            title = title_key(target.target_title)
            exact = [t for t in candidates if title_key(t.data.title) == title]
            candidates = exact or [
                t
                for t in candidates
                if title in title_key(t.data.title)
                or _short_title_match(title, title_key(t.data.title))
            ]
        elif target.task_id is None and target.position is None and not target.recent:
            raise ReferenceUnavailable("请指定待办标题、编号或清单中的序号。")
        if not candidates:
            raise ReferenceUnavailable("找不到对应的待办，或清单已经变化。请核对目标。")
        if any(
            t.id in self.current and t.version != self.current[t.id].version for t in candidates
        ):
            raise ReferenceUnavailable("这项待办已变化，请重新核对。")
        return candidates

    def _select(self, groups: list[list[Task]], patch: dict | None = None):
        """先核对所有目标。需要消歧时只在本机给用户显示候选，不上传任务详情。"""
        for candidates in groups:
            if len(candidates) > 1:
                choice = PendingSelection(tuple(tuple(map(_ref, g)) for g in groups), patch)
                verb = "删除" if patch is None else "修改"
                lines = [f"有多项待办符合条件，你想{verb}哪一项？可以说序号或标题。"]
                lines.extend(
                    f"{n}. 「{t.topic or '主聊天'}」{t.data.title} · {t.data.due or '未设日期'}"
                    for n, t in enumerate(candidates, 1)
                )
                return self._defer(choice, "\n".join(lines))
        if patch is not None:
            return self._apply_patch(groups[0][0], patch)
        return self._preview_delete(list({g[0].id: g[0] for g in groups}.values()))

    def resolve_target(self, args: TaskTarget):
        pending = self.turn.memory.pending_action
        if not self.turn.use_history or not isinstance(pending, PendingSelection):
            return {"status": "unavailable"}
        try:
            current = self._restore(tuple(ref for group in pending.groups for ref in group))
        except ReferenceUnavailable as exc:
            self.turn.memory.pending_action = None
            return self._stop(str(exc))
        by_ref = {_ref(t): t for t in current}
        groups = [[by_ref[ref] for ref in group] for group in pending.groups]
        i = pending.unresolved
        try:
            groups[i] = self._candidates(args, groups[i], choosing=True)
        except ReferenceUnavailable:
            return self._stop("无法匹配刚才的候选，请指定其中一项。")
        return self._select(groups, pending.patch)

    def delete(self, args: DeleteTasks):
        try:
            if args.overdue_days is not None and args.targets != "overdue":
                return {"error": "按逾期天数选择时，使用 targets=overdue 并保留 overdue_days。"}
            if args.targets == "overdue":
                today = self.turn.today
                items = _find_tasks(self.board, today, TaskFilters(period="逾期"))
                if not items:
                    return self._stop("当前没有逾期的未完成待办，没有删除任何任务。")
                if args.overdue_days is not None:
                    matches = [t for t in items if t.overdue_days(today) == args.overdue_days]
                    if not matches:
                        ages = {t.overdue_days(today) for t in items}
                        summary = f"另有 {len(items)} 项逾期"
                        if len(ages) == 1:
                            summary += f" {min(ages)} 天"
                        return self._stop(
                            f"截至 {today}，没有逾期 {args.overdue_days} 天的待办。"
                            f"{summary}。未删除任何待办。"
                        )
                    items = matches
                return self._preview_delete(items)
            if args.targets == "shown":
                if self.turn.memory.pending_is_latest and isinstance(
                    self.turn.memory.pending_action, PendingDelete
                ):
                    # “刚才那组”指向最近的删除预览，按原 ID 和版本重新确认。
                    return self.reopen(Input())
                # 只接受上一轮已展示、可核对的快照。不能重跑条件或使用本轮尚未展示的结果。
                focus = self.turn.working.previous
                if self.turn.memory.personal_mode and not isinstance(focus, TaskFocus):
                    # 只允许已展示的旧清单，不能把尚未给用户看过的本轮查询当成授权。
                    if isinstance(self.turn.working.related, TaskFocus):
                        focus = self.turn.working.related
                if (
                    not self.turn.use_history
                    or not isinstance(focus, TaskFocus)
                    or not focus.displayed
                    or focus.operation not in ("list", "add")
                    or self.turn.memory.pending_is_latest
                ):
                    raise ReferenceUnavailable("没有可核对的上一组待办，请重新查看。")
                items = self._restore(focus.displayed)
                if not all(t.active for t in items):
                    raise ReferenceUnavailable("展示的待办已不可用或含已结束项，请重新核对。")
                return self._preview_delete(items)
            active = self.board.tasks()
            groups = [self._candidates(target, active) for target in args.targets]
        except ReferenceUnavailable as exc:
            return self._stop(str(exc) + " 本次未删除。")
        return self._select(groups)

    def _preview_delete(self, items: list[Task]):
        lines = [f"将删除 {len(items)} 项待办，移至「已取消」，以后可以恢复。"]
        for t in items:
            detail = describe(t.data, t.topic, due_label=_due_label(t, self.turn.today))
            lines.append(f"#{t.id} · {detail}")
        if not self.turn.permissions.approve(
            "tasks.write", "\n\n".join(lines), operation="tasks.delete"
        ):
            return self._defer(PendingDelete(tuple(map(_ref, items))), "已取消删除，待办没有变化。")
        try:
            saved = self.board.cancel_tasks(
                items, interaction_id=self.turn.interaction_id, epoch=self.turn.epoch
            )
        except TaskConflict:
            return self._stop("待办或授权已变化，本次未删除。")
        receipt = f"已移至「已取消」 {len(saved)} 项，可在「正在做」中恢复。\n" + "\n".join(
            f"{i}. {t.data.title}" for i, t in enumerate(saved, 1)
        )
        self.turn.memory.pending_action = None
        focus = TaskFocus(
            filters=TaskFilters(include_closed=True),
            items=tuple(map(_ref, saved)),
            operation="delete",
        )
        self.turn.working.record(focus)
        return ToolResult.local(receipt, status="saved", details=focus, committed=True)

    def save(self, args: Change):
        if args.status == "cancelled":
            target = TaskTarget.model_validate(
                args.model_dump(include=set(TaskTarget.model_fields))
            )
            if not (target.task_id or target.target_title or target.position or target.recent):
                target = target.model_copy(update={"target_title": args.title})
            return self.delete(DeleteTasks(targets=[target]))
        patch = args.model_dump(exclude_none=True, exclude=set(TaskTarget.model_fields))
        try:
            if "due" in patch:
                patch["due"] = deadline(patch["due"], self.turn.today)
            if args.task_id or args.position or args.target_title or args.recent:
                tasks = self.board.tasks(
                    include_closed=bool(
                        args.task_id or args.position or args.recent or args.status == "todo"
                    )
                )
                return self._select([self._candidates(args, tasks)], patch)
            topic_id = self._topic_for_new(args.topic)
        except ReferenceUnavailable as exc:
            return self._stop(str(exc))
        except TaskConflict:
            return {"status": "wrong_topic"}
        except LookupError:
            return {"status": "unknown_topic", "message": "请用户先创建专题。"}
        except (ValueError, OverflowError):
            return {"status": "invalid", "message": "请核对截止时间。"}
        return self._apply_patch(None, {**patch, "topic_id": topic_id})

    def _apply_patch(self, previous: Task | None, patch: dict):
        base = previous.data.model_dump() if previous else {}
        try:
            data = TaskDraft.model_validate({**base, **patch})
        except ValidationError:
            return {"status": "invalid", "message": "请核对标题、日期和进展。"}
        return self._preview_save(data, previous)

    def _preview_save(self, data: TaskDraft, previous: Task | None):
        topic_id = data.topic_id
        try:
            topic = self.board.topic_name(topic_id)
        except ValueError:
            return self._stop("原专题已不可用，本次未保存。")
        if previous and previous.data == data:
            return self._stop("任务没有变化，无需重复保存。")
        if not previous and any(
            t.data.topic_id == topic_id and t.data.title.casefold() == data.title.casefold()
            for t in self.board.tasks()
        ):
            return {"status": "exists", "message": "已有同名待办，请先查询并修改已有任务。"}
        before = (
            f"原记录 #{previous.id}\n{describe(previous.data, topic)}\n\n更改后"
            if previous
            else "新建任务"
        )
        prompt = (
            f"将保存任务到本机 · {before}\n{describe(data, topic)}\n\n"
            "确认后主聊天和所属专题可见以上任务字段。跨会话查看原话需另行确认。"
        )
        if not self.turn.permissions.approve("tasks.write", prompt):
            return self._defer(
                PendingSave(data, _ref(previous) if previous else None),
                "已取消任务变更，原有进展保持不变。",
            )
        try:
            saved = self.board.save(
                data,
                previous=previous,
                interaction_id=self.turn.interaction_id,
                epoch=self.turn.epoch,
            )
        except TaskConflict:
            return self._stop("任务已有变更或存在同名待办，请重新核对后再操作。")
        receipt = f"本机已{'更新' if previous else '添加'}任务 #{saved.id} · 版本 {saved.version}\n{describe(saved.data, topic)}"
        self.turn.memory.pending_action = None
        if previous:
            focus = self.turn.working.record_change(_ref(saved))
        else:
            focus = TaskFocus(filters=TaskFilters(), items=(_ref(saved),), operation="add")
            self.turn.working.record(focus)
        logger.info("[Tasks] 已确认任务变更 · 版本 %d", saved.version)
        return ToolResult.local(receipt, status="saved", details=focus, committed=True)
