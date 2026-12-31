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
        """紧邻一轮的工具事实可能被续问。仅影响是否核验，不预判话题或指定工具。"""
        if not self.turn.use_history or not self.memory.allow_context:
            return False
        context = self.memory.context
        last = context.digest.covered + len(context)
        return any(ns and ns[-1] == last for ns in self.turn.working.topics.turns.values())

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
        if turn.tools.is_available("search_campus_guides"):
            instruction += (
                "\n深大办事实务用 search_campus_guides 核实。概览和对比用 overview=true，"
                "按用户提出的主题或人群合为一批 query 和 aspects。用简短检索词，避免把猜测的手续加进问题。"
                "先看 coverage 和原文，足以回答用户所问就综合作答。重要缺口才用 within 集中补读，避免换词反复查同一事。"
                "办理材料须注明适用对象、环节与可选关系。"
                "以原文的学校、校区、学院、身份、学年为准，往期安排注明年份，entry 仅指路。"
                "假设身份只用于本题。只回答查实的部分，未覆盖的要点说明缺口。公开指南不能证明个人记录。链接由本机附上。"
            )
        if turn.tools.is_available("query_sports_venues"):
            instruction += (
                "\n场馆的 venue_overview 汇总本轮多次查询，sampled 是抽样，未查不能推断有无空场。"
                "找场地时优先说可行选项，minutes_to_start 是查询时距开场的分钟数，不猜用户位置或路程。"
                "可约时段只证明各自的余量，不能据此推断能否连订或不可用的原因。"
                "time_range 是筛选条件，实际场次看 times，暂不可选不代表已满。"
                "正文聚焦当前问题和建议理由，次要选项可交给卡片，避免重复整张时间表或沿用上一题的建议。"
            )
        if turn.tools.is_available("book_sports_venue"):
            instruction += (
                "\n查场馆时按需核实余量或报价。只有用户委托预约或取消才发起操作，"
                "由本人点击确认卡后提交。旧卡不再有效，重复委托也需核实。"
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
                "可沿用历史资料回答比较、计算等追问。需要最新状态时主动查到能回答问题的依据。"
                "回答聚焦当前问题，沿用原名和原列表序号。未知状态、原因和操作流程不要猜测。"
                "有时效的校内安排和提醒优先查公文通。区分通知原文和个人建议，"
                "具体要求以正文为准。公文链接由本机附上。"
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
