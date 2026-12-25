"""组装一次提问的上下文，只在回复完成后发布本轮引用。"""

from pydantic import Field

from app.memory import portrait
from app.memory.schemas import MemorySchema, ProfileText
from app.memory.tools import MemoryTurn
from app.tool_registry import Tool
from app.working_memory import HistoryTopic, NoticeFocus, TopicMemory


class OperationQuery(MemorySchema):
    topics: list[HistoryTopic] = Field(min_length=1, max_length=4)
    terms: list[ProfileText] = Field(default_factory=list, max_length=5)


class ContextManager:
    def __init__(self, turn: MemoryTurn, *, auto_recall: bool):
        self.turn = turn
        self.memory = turn.memory
        self.auto_recall = auto_recall

    def prepare(self, messages):
        prepared = self.turn.prepare_messages(messages, auto_recall=self.auto_recall)
        if self.memory.personal_mode and self.turn.use_history and self.turn.working.topics.turns:
            self.turn.tools.register(
                Tool(
                    "recall_operations",
                    "切换话题后按领域、名称找回当前会话展示过的公文、待办、小巴或场馆操作。历史摘录仅用于定位，最新状态请调用对应工具。",
                    OperationQuery,
                    self.recall_operations,
                    reusable=True,
                )
            )
        return prepared

    def recall_operations(self, args: OperationQuery):
        turn = self.turn
        if not (turn.use_history and self.memory.allow_context and turn.permissions.current()):
            return {"status": "skipped"}
        index = turn.working.topics
        context = self.memory.context
        _, selected = index.select(context, args.topics, args.terms, recent=False)
        rows = []
        used = set()
        for n in sorted(selected or (), reverse=True):
            ix = n - context.digest.covered - 1
            if not 0 <= ix < len(context.history):
                continue
            pair = context.history[ix]
            rows.append(
                {
                    "date": pair.day.isoformat(),
                    "user": pair.question[:240],
                    "assistant": pair.answer[:600],
                }
            )
            used.add(n)
            if len(rows) >= 4:
                break
        if "notices" in args.topics:
            turn.working.recalled_notices = index.notice_keys(used)
        return {"status": "ok" if rows else "empty", "history": rows[::-1]}

    def compose(self, messages, tasks=None):
        turn = self.turn
        current = portrait.personalize(turn, messages) if self.auto_recall else messages
        include_history = turn.use_history and turn.permissions.current()
        if not include_history:
            turn.working.clear()
        today = turn.today
        instruction = (
            f"\n【本轮本机日期】今天是{today}，星期{'一二三四五六日'[today.weekday()]}。"
            "历史中的相对时间按消息当日理解。"
        )
        if turn.tools.is_available("book_sports_venue"):
            instruction += (
                "用户重新提出场馆操作就是新请求，历史只帮助定位目标，旧成功或失败文案不能代表当前状态。"
                "预约用 book_sports_venue，工具会先查重、查余量再出卡。项目不确定可查 query_sports_venues。"
                "查订单或核实历史结果用 list_sports_bookings，取消用 cancel_sports_booking。"
                "没有待点击的旧卡。聊天发起后，确认卡在输入框上方，本人点击「确认预约」才提交。"
                "仅根据本轮工具说明操作结果、支付状态或失败原因。"
            )
        focus = turn.working.previous
        browsing = (
            isinstance(focus, NoticeFocus)
            and turn.tools.is_available(focus.tool)
            and not self.memory.pending_is_latest
        )
        event = focus.summary() if browsing and focus else None
        if tasks and turn.tools.is_available("list_tasks"):
            instruction += tasks.instruction(include_pending=include_history and not browsing)
            if not browsing:
                event = tasks.observation()
        # 补上本机工具留下的对话空缺。不能把更早的操作错放到最新一次问答后。
        before_last = None
        if self.memory.personal_mode and include_history:
            instruction += "同会话摘录可能不连续，按本轮话题选用。"
            if turn.tools.is_available("recall_operations"):
                instruction += "需要找回早先操作对象时可用 recall_operations。"

            instruction += (
                "可综合多个来源。当前状态以本轮工具结果为准，引用对象沿用原名和原列表序号。"
                "公文事实须有对应证据，列表不足时查正文。公文链接由本机附上。"
            )
        elif include_history and event:
            observation = {"role": "assistant", "content": event}
            if focus and focus.interrupted and not self.memory.pending_is_latest:
                before_last = observation
                instruction += "用户更正后，按更正内容定位相关对象。"
            else:
                instruction += "可结合最近操作理解简短回复。"
                current = [current[0], observation, *current[1:]]
        if include_history:
            instruction += turn.working.instruction(turn.tools)
        current = [
            {**current[0], "content": current[0]["content"] + instruction},
            *current[1:],
        ]
        return self.memory.compose(
            current,
            turn.tools.schemas(),
            include=include_history,
            before_last=before_last,
            today=today,
        )

    def finish(self, answer: str) -> str:
        turn = self.turn
        current = turn.permissions.current()
        previous = turn.working.previous
        self.memory.pending_is_latest = current and turn.use_history and turn.working.deferred
        if self.memory.personal_mode and current and turn.use_history and self.memory.allow_context:
            # 仅提交本轮真实操作，未触及的话题保留原引用，切换话题不等同于清空。
            if turn.working.pending:
                self.memory.focus = turn.working.finish(answer)
                self.memory.related = turn.working.secondary
            else:
                self.memory.focus, self.memory.related = previous, turn.working.related
            self.memory.topics = turn.working.topics
            if turn.working.deferred:
                turn.working.touched = {"tasks"}
            if self.memory.context.max_turns is None:
                number = self.memory.context.digest.covered + len(self.memory.context) + 1
                self.memory.topics.index(turn.working.touched, number, turn.working.opened_notices)
                if "notices" in turn.working.touched:
                    active = turn.working.current(NoticeFocus)
                    original = next(
                        (f for f in (previous, turn.working.related) if isinstance(f, NoticeFocus)),
                        None,
                    )
                    if active and (
                        not original
                        or active.items != original.items
                        or active.offset != original.offset
                    ):
                        self.memory.topics.notice_list_turn = (
                            number if len(active.items) > 1 else None
                        )
            return answer
        self.memory.topics = TopicMemory()
        if current and turn.use_history and turn.working.pending:
            self.memory.focus = turn.working.finish(answer)
            self.memory.related = turn.working.secondary
        elif (
            current
            and turn.use_history
            and self.memory.allow_context
            and previous
            and previous.can_resume
        ):
            # 中间有一句澄清时多保留一次引用，避免覆盖最新一轮正常问答。
            self.memory.focus = previous.model_copy(update={"interrupted": True})
            self.memory.related = turn.working.related
        else:
            self.memory.focus = self.memory.related = None
        if not current:
            self.memory.allow_context = False
        return answer
