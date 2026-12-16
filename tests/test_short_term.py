from app.memory.short_term import ShortTermMemory


def test_add_memory():
    memory = ShortTermMemory(max_turns=3)

    memory.add_turn("我叫小明", "你好，小明")

    assert len(memory) == 1

    assert memory.get_messages() == [
        {"role": "user", "content": "我叫小明"},
        {"role": "assistant", "content": "你好，小明"}
    ]


def test_memory_window():
    memory = ShortTermMemory(max_turns=2)

    memory.add_turn("A", "回复A")
    memory.add_turn("B", "回复B")
    memory.add_turn("C", "回复C")

    messages = memory.get_messages()

    assert len(memory) == 2
    assert len(messages) == 4
    assert messages[0]["content"] == "B"
    assert messages[-1]["content"] == "回复C"


def test_clear_memory():
    memory = ShortTermMemory()

    memory.add_turn("你好", "你好")

    memory.clear()

    assert len(memory) == 0
    assert memory.get_messages() == []