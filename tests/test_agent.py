from app.agent import CampusAgent


def test_agent_chat():
    calls = []

    def fake_generate(messages):
        calls.append(messages)
        return "收到"

    agent = CampusAgent(generate=fake_generate)

    agent.chat("我叫小明")
    agent.chat("我叫什么？")

    assert calls[0][-1] == {
        "role": "user",
        "content": "我叫小明"
    }

    assert calls[1][1:] == [
        {"role": "user", "content": "我叫小明"},
        {"role": "assistant", "content": "收到"},
        {"role": "user", "content": "我叫什么？"},
    ]

    assert agent.turn_count == 2


def test_agent_clear_memory():
    def fake_generate(messages):
        return "你好"

    agent = CampusAgent(generate=fake_generate)

    agent.chat("我叫小明")

    assert agent.turn_count == 1

    agent.clear_memory()

    assert agent.turn_count == 0
