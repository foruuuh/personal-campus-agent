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
        instruction = f"\n今天是{today}，星期{'一二三四五六日'[today.weekday()]}。"
        focus = turn.working.previous
        browsing = isinstance(focus, NoticeFocus) and turn.tools.is_available(focus.tool)
        event = focus.summary() if browsing else None
        if tasks and turn.tools.is_available("list_tasks"):
            instruction += tasks.instruction(include_pending=not browsing)
            if not browsing:
                event = tasks.observation()
        # 只补充最近操作的摘要。后台保留的待办草稿不能覆盖正在浏览的公文。
        if event:
            current = [current[0], {"role": "assistant", "content": event}, *current[1:]]
        instruction += turn.working.instruction(turn.tools)
        current = [
            {**current[0], "content": current[0]["content"] + instruction},
            *current[1:],
        ]
        return self.memory.compose(current, turn.tools.schemas(), include=turn.use_history)

    def finish(self, answer: str) -> str:
        turn = self.turn
        current = turn.permissions.current()
        if current and turn.use_history and turn.working.pending:
            self.memory.focus = turn.working.finish(answer)
            self.memory.related = turn.working.secondary
        elif (
            current
            and turn.use_history
            and self.memory.allow_context
            and isinstance(turn.working.previous, NoticeFocus)
            and turn.working.previous.remaining
            and not turn.working.previous.interrupted
        ):
            # 模型先问了一句澄清时，给接下来的补充保留一次未浏览完的列表。
            self.memory.focus = turn.working.previous.model_copy(update={"interrupted": True})
            self.memory.related = turn.working.related
        else:
            self.memory.focus = self.memory.related = None
        if not current:
            self.memory.allow_context = False
        return answer
