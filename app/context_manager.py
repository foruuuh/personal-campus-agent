"""组装一次提问的上下文，只在回复完成后发布本轮引用。"""

from app.memory import portrait
from app.memory.tools import MemoryTurn
from app.working_memory import NoticeFocus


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
        event = focus.summary() if browsing else None
        if tasks and turn.tools.is_available("list_tasks"):
            instruction += tasks.instruction(include_pending=not browsing)
            if not browsing:
                event = tasks.observation()
        # 补上本机工具留下的对话空缺。不能把更早的操作错放到最新一次问答后。
        before_last = None
        if self.memory.personal_mode and turn.use_history:
            # 上一轮的真实问题和回答已按顺序放入上下文，别用另一个助手回复覆盖追问。
            instruction += (
                "简短回复承接最近的相关问答。需要时直接读取待办、公文和画像，"
                "重要变更由工具一次预览确认，不要再口头征求同意。"
            )
        elif event:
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
        instruction += turn.working.instruction(turn.tools)
        current = [
            {**current[0], "content": current[0]["content"] + instruction},
            *current[1:],
        ]
        return self.memory.compose(
            current,
            turn.tools.schemas(),
            include=turn.use_history,
            before_last=before_last,
            today=today,
        )

    def finish(self, answer: str) -> str:
        turn = self.turn
        current = turn.permissions.current()
        previous = turn.working.previous
        self.memory.pending_is_latest = current and turn.use_history and turn.working.deferred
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
