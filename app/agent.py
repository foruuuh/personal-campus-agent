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
                "content": "你是一个个人校园助手，帮助大学生管理学习、课程和日常生活。",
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
