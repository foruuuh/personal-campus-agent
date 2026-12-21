from collections.abc import Callable

from app.memory.short_term import ShortTermMemory


Messages = list[dict[str, str]]


class CampusAgent:
    def __init__(
        self,
        generate: Callable[[Messages], str],
        max_turns: int = 5,
    ):
        self._generate = generate
        self._memory = ShortTermMemory(max_turns=max_turns)

    def chat(self, question: str) -> str:
        question = question.strip()
        if not question:
            raise ValueError("问题不能为空")

        messages = [
            {
                "role": "system",
                "content": (
                    "你是一个个人校园助手，帮助大学生管理学习、课程和日常生活。"
                    "需要计算时使用可用工具。若下一步取决于上一步结果，等结果返回后再决定。"
                    "缺少必要信息时向用户追问。已有足够信息就直接回答，不重复相同的调用。"
                ),
            }
        ]
        messages.extend(self._memory.get_messages())
        messages.append({"role": "user", "content": question})

        answer = self._generate(messages)
        self._memory.add_turn(question, answer)
        return answer

    def clear_memory(self) -> None:
        self._memory.clear()

    @property
    def turn_count(self) -> int:
        return len(self._memory)
