"""组装一次提问的上下文，只在回复完成后发布本轮引用。"""

import logging

from app.memory import portrait
from app.memory.tools import MemoryTurn
from app.working_memory import NoticeFocus, TopicMemory

logger = logging.getLogger("campus.trace")


class ContextManager:
    def __init__(self, turn: MemoryTurn, *, auto_recall: bool, auto_extract: bool):
        self.turn = turn
        self.memory = turn.memory
        self.auto_recall = auto_recall
        self.auto_extract = auto_extract

    def prepare(self, messages):
        # 预检可能在本机处理记忆，或者改变后续可调用的工具。
        return self.turn.prepare_messages(
            messages, auto_recall=self.auto_recall, auto_extract=self.auto_extract
        )

    def compose(self, messages, tasks=None):
        turn = self.turn
        current = portrait.personalize(turn, messages) if self.auto_recall else messages
        if not turn.use_history or not turn.permissions.current():
            turn.working.clear()
        # 本轮选择只影响发给模型的消息，不改历史、工具权限或用户已经确认的数据。
        include_history = turn.use_history and turn.history_scope != "standalone"
        recent_only = turn.history_scope == "recent"
        topics = turn.history_topics
        index = turn.working.topics
        selected = None
        if turn.use_history and index.turns and (recent_only or topics or turn.history_terms):
            topics, selected = index.select(
                self.memory.context,
                topics,
                turn.history_terms,
                recent=recent_only,
                standalone=not include_history,
            )
            if selected:
                if not include_history:
                    turn.history_scope = "recent"
                    recent_only = True
                include_history = True
        turn.history_topics = topics
        if include_history and selected and "notices" in topics and self.memory.personal_mode:
            turn.working.recalled_notices = index.notice_keys(selected)
        scope = "仅本轮" if not include_history else "最近相关问答" if recent_only else "会话上下文"
        logger.info("[Context] 历史范围 · %s · %s", scope, topics)
        today = turn.today
        instruction = (
            f"\n【本轮本机日期】今天是{today}，星期{'一二三四五六日'[today.weekday()]}。"
            "历史对话和摘要中的相对日期只针对当时，回答当前情况要按本轮日期重新判断。"
        )
        focus = turn.working.previous
        browsing = (
            isinstance(focus, NoticeFocus)
            and turn.tools.is_available(focus.tool)
            and not self.memory.pending_is_latest
        )
        if topics:
            browsing = "notices" in topics and "tasks" not in topics
        event = focus.summary() if browsing and focus else None
        if tasks and turn.tools.is_available("list_tasks"):
            instruction += tasks.instruction(
                include_pending=include_history
                and not browsing
                and (not topics or "tasks" in topics)
            )
            if not browsing:
                event = tasks.observation()
        # 补上本机工具留下的对话空缺。不能把更早的操作错放到最新一次问答后。
        before_last = None
        if self.memory.personal_mode and turn.use_history:
            # 上一轮的真实问题和回答已按顺序放入上下文，别用另一个助手回复覆盖追问。
            instruction += {
                "inspect": "这轮关注查询结果。历史操作只用于理解对象，不要把过去的操作继续执行。",
                "compare": "这轮关注比较。先核对各对象的实际值，再作结论，区分日期、时刻和不同事件。",
                "change": "用户希望实际办理。目标清楚就调用工具，预览由本机展示，文字描述不会触发任何操作。",
            }.get(turn.request_kind, "")
            if include_history:
                instruction += "回放的是同会话检索到的候选问答，可能不连续。结合用户所指对象选择，勿串用不同事项的参数。"
            instruction += (
                "需要时直接读取待办、公文和画像，重要变更由工具一次预览确认，不要再口头征求同意。"
                "当前剩余项、最新清单、车辆定位或生效提醒要查对应工具，历史仅用于定位和比较。"
                "用户点名的对象保留完整标题。"
                "同一问题可以涉及多个来源，分别核对后综合回答。待办清单不包含所有校园通知。"
                "公文列表决定序号，之前打开的一篇不代表整张列表。公文事实要有对应原文依据，信息不足时读取详情，"
                "尤其留意资格限制与时间。正文未提供的信息不要推断。链接和写入回执由程序生成，勿自行输出。"
            )
        elif include_history and event:
            observation = {"role": "assistant", "content": event}
            if focus and focus.interrupted and not self.memory.pending_is_latest:
                before_last = observation
                instruction += (
                    "用户纠正话题时，承接最近匹配的本机清单，不要让上一条跑题回复覆盖用户目标。"
                )
            else:
                instruction += (
                    "简短答复优先承接紧邻的本机操作摘要。目标不清时澄清，勿跳回更早话题。"
                )
                current = [current[0], observation, *current[1:]]
        if include_history:
            instruction += turn.working.instruction(
                turn.tools, include_related=not recent_only, topics=topics
            )
        current = [
            {**current[0], "content": current[0]["content"] + instruction},
            *current[1:],
        ]
        return self.memory.compose(
            current,
            turn.tools.schemas(),
            include=include_history,
            recent_only=recent_only,
            selected_turns=selected,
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
            and turn.history_scope != "standalone"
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
