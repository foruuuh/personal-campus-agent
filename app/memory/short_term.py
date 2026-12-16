from collections import deque


class ShortTermMemory:
    def __init__(self, max_turns: int = 5):
        if max_turns < 1:
            raise ValueError("记忆轮数必须大于0")

        self.history: deque[tuple[str, str]] = deque(
            maxlen=max_turns
        )

    def add_turn(
        self,
        user_input: str,
        assistant_output: str
    ) -> None:
        self.history.append(
            (user_input, assistant_output)
        )

    def get_messages(self) -> list[dict[str, str]]:
        messages = []

        for user_input, assistant_output in self.history:
            messages.append({
                "role": "user",
                "content": user_input
            })

            messages.append({
                "role": "assistant",
                "content": assistant_output
            })

        return messages

    def clear(self) -> None:
        self.history.clear()

    def __len__(self) -> int:
        return len(self.history)
    