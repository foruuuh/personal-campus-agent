"""组装一次提问的上下文，只在回复完成后发布本轮引用。"""

from app.memory import portrait
from app.memory.tools import MemoryTurn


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
        if tasks and turn.tools.is_available("list_tasks"):
            instruction += tasks.instruction()
            if event := tasks.observation():
                # 工具回执仅存本机。把无敏感字段的操作摘要放在旧聊天之后，
                # 避免模型把更早的计划当成刚发生的交互。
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
        else:
            self.memory.focus = self.memory.related = None
        if not current:
            self.memory.allow_context = False
        return answer
