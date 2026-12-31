"""组装一次提问的上下文，只在回复完成后发布本轮引用。"""

from datetime import datetime

from pydantic import Field

from app.campus.szu.sports.models import CHINA
from app.knowledge.catalog import CATALOG, linked_guides, without_footer
from app.memory import portrait
from app.memory.schemas import MemorySchema, ProfileText
from app.memory.tools import MemoryTurn
from app.runtime.working_memory import HistoryTopic, NoticeFocus, TopicMemory
from app.tools.registry import Tool


def campus_now() -> datetime:
    """学校业务用 UTC+8，不依赖设备时区或附加的时区数据库。"""
    return datetime.now(CHINA)


class OperationQuery(MemorySchema):
    topics: list[HistoryTopic] = Field(min_length=1, max_length=5)
    terms: list[ProfileText] = Field(default_factory=list, max_length=5)


class ContextManager:
    def __init__(self, turn: MemoryTurn, *, auto_recall: bool, now: datetime | None = None):
        self.turn = turn
        self.memory = turn.memory
        self.auto_recall = auto_recall
        self.now = now.astimezone(CHINA) if now is not None else campus_now()
        self.previous_guides: tuple[str, ...] = ()

    @property
    def follows_query(self) -> bool:
        """紧邻一轮的校园事实可能被续问。仅影响是否核验，不预判话题或指定工具。

        待办是用户自己的记录，不需要校方依据，续问时不因此核验。
        """
        if not self.turn.use_history or not self.memory.allow_context:
            return False
        context = self.memory.context
        last = context.digest.covered + len(context)
        return any(
            topic != "tasks" and numbers and numbers[-1] == last
            for topic, numbers in self.turn.working.topics.turns.items()
        )

    def prepare(self, messages):
        prepared = self.turn.prepare_messages(messages, auto_recall=self.auto_recall)
        if self.memory.personal_mode and self.turn.use_history and self.turn.working.topics.turns:
            self.turn.tools.register(
                Tool(
                    "recall_operations",
                    "按主题、名称找回本会话展示过的公文、待办、小巴、场馆或办事指南。历史摘录用于定位，最新状态请调用对应工具。",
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
                    "assistant": without_footer(pair.answer)[:600],
                }
            )
            used.add(n)
            if len(rows) >= 4:
                break
        if "notices" in args.topics:
            turn.working.recalled_notices = index.notice_keys(used)
        result = {"status": "ok" if rows else "empty", "history": rows[::-1]}
        if (
            "sports" in args.topics
            and index.sports_cards
            and turn.tools.is_available("query_sports_venues")
        ):
            result.update(
                status="ok",
                sports_cards=[
                    {"position": i, **query.model_dump(exclude_none=True, mode="json")}
                    for i, query in enumerate(index.sports_cards, 1)
                ],
            )
        return result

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
            f"\n【深圳时间】本轮开始于 {self.now:%Y-%m-%d %H:%M}（UTC+8）。"
            "校园服务按深圳时间理解相对日期与时段，实时状态看最新查询。"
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
            instruction += "\n同会话摘录可能不连续。"
            if turn.tools.is_available("recall_operations"):
                instruction += "找回早先展示过的对象可用 recall_operations。"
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
        prompt = self.memory.compose(
            current,
            turn.tools.schemas(),
            include=include_history,
            before_last=before_last,
            today=today,
        )
        # 只有可见的紧邻一轮引用可用于定向补读。上一轮原文不作为本轮证据。
        if (
            include_history
            and turn.tools.is_available("search_campus_guides")
            and len(prompt) > 2
            and prompt[-2]["role"] == "assistant"
        ):
            footer = prompt[-2]["content"].rpartition("\n\n")[-1]
            self.previous_guides = tuple(g.code for g in linked_guides(footer))
            if self.previous_guides:
                turn.tools.evidence.previous_codes = self.previous_guides
                references = "、".join(f"{c}《{CATALOG[c].title}》" for c in self.previous_guides)
                prompt = list(prompt)
                prompt[-2] = {
                    **prompt[-2],
                    "content": without_footer(prompt[-2]["content"])
                    + "\n上轮引用清单（相关追问可用 within 重新查证）"
                    + references,
                }
        return [
            {**m, "content": without_footer(m["content"])} if m["role"] == "assistant" else m
            for m in prompt
        ]

    def finish(self, answer: str, *, displayed: str | None = None) -> str:
        # 回执内的编号只用于展示该操作，不能改变独立查询的列表顺序。
        shown = answer if displayed is None else displayed
        turn = self.turn
        current = turn.permissions.current()
        previous = turn.working.previous
        self.memory.pending_is_latest = current and turn.use_history and turn.working.deferred
        if current and turn.use_history:
            turn.working.bind_presentation(turn.tools.run)
        if self.memory.personal_mode and current and turn.use_history and self.memory.allow_context:
            # 仅提交本轮真实操作，未触及的话题保留原引用，切换话题不等同于清空。
            if turn.working.pending:
                self.memory.focus = turn.working.finish(shown)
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
            self.memory.focus = turn.working.finish(shown)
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
