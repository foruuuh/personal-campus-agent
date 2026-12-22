import json
import logging

import pytest
from app.agent import CampusAgent
from app.tool_calling import AgentLoopError, registry, run_with_tools


def room_call(room, call_id="call_1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "room_capacity",
            "arguments": json.dumps({"building": 1, "room": room}),
        },
    }


def test_default_chat_has_no_built_in_tools():
    assert registry.schemas() == []

    def answer(messages, tool_choice):
        assert tool_choice == "none"
        return {"content": "共 65 分钟"}

    assert run_with_tools([], answer) == "共 65 分钟"


def tool_request(*calls):
    return {"role": "assistant", "tool_calls": list(calls)}


def test_room_call(room_tools):
    def fake_request(messages, tool_choice):
        if tool_choice == "auto":
            return tool_request(room_call(3))

        assert tool_choice == "none"

        assert messages[-2]["tool_calls"][0]["id"] == "call_1"

        result = messages[-1]

        assert result["role"] == "tool"
        assert result["tool_call_id"] == "call_1"

        assert json.loads(result["content"]) == {"seats": 30}

        return {"role": "assistant", "content": "共 30 个座位"}

    messages = [{"role": "user", "content": "3 号教室有多少座位？"}]

    answer = run_with_tools(messages, fake_request, tools=room_tools, max_tool_rounds=1)

    assert answer == "共 30 个座位"


def test_replan_and_remember_only_the_final_answer(room_tools, caplog):
    """第二次工具调用取决于第一次的查询结果。"""
    caplog.set_level(logging.INFO, logger="campus.trace")
    requests = []

    def fake_request(messages, tool_choice):
        requests.append((tool_choice, messages))
        if messages[-1]["role"] == "user":
            if messages[-1]["content"] == "还记得吗？":
                return {"content": "记得"}
            return tool_request(room_call(3, "first"))

        seats = [json.loads(m["content"])["seats"] for m in messages if m["role"] == "tool"]
        if seats[-1] < 40:
            assert tool_choice == "auto"
            return tool_request(room_call(5, "second"))

        assert seats == [30, 50]
        assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["first", "second"]
        return {"content": "5 号教室有 50 个座位"}

    agent = CampusAgent(
        generate=lambda messages: run_with_tools(messages, fake_request, tools=room_tools)
    )
    question = "需要 40 个座位，先查 3 号教室，不够再看 5 号。"
    answer = agent.chat(question)
    assert answer == "5 号教室有 50 个座位"
    assert agent.turn_count == 1
    assert [mode for mode, _ in requests] == ["auto"] * 3
    assert [len(messages) for _, messages in requests] == [2, 4, 6]
    assert [r.getMessage() for r in caplog.records if r.name == "campus.trace"] == [
        "\n[Agent Loop] 第 1 次模型请求",
        "\n[Tool Call] room_capacity",
        '[Arguments] {"building":1,"room":3}',
        '[Tool Result] {"seats":30}',
        "\n[Agent Loop] 第 2 次模型请求",
        "\n[Tool Call] room_capacity",
        '[Arguments] {"building":1,"room":5}',
        '[Tool Result] {"seats":50}',
        "\n[Agent Loop] 第 3 次模型请求",
    ]

    agent.chat("还记得吗？")
    assert requests[-1][1][1:] == [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer},
        {"role": "user", "content": "还记得吗？"},
    ]


def test_batch_pairs_each_result_with_its_call(room_tools):
    original = [{"role": "user", "content": "比较两间教室"}]
    batch = tool_request(room_call(3, "a"), room_call(5, "b"))

    def fake_request(messages, tool_choice):
        if messages[-1]["role"] == "user":
            return batch
        assert messages[1] == batch
        assert [(m["tool_call_id"], json.loads(m["content"])["seats"]) for m in messages[2:]] == [
            ("a", 30),
            ("b", 50),
        ]
        return {"content": "比较完成"}

    assert run_with_tools(original, fake_request, tools=room_tools) == "比较完成"
    assert len(original) == 1


def test_repeat_calls_reuse_one_result_per_question_and_keep_ids(room_tools, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    execute = room_tools.execute
    executions = []

    def count(name, arguments):
        executions.append(name)
        return execute(name, arguments)

    def repeat(messages, tool_choice):
        if not messages:
            other = room_call(3, "b")
            other["function"]["arguments"] = '{"room":3,"building":1}'
            return tool_request(room_call(3, "a"), other)
        if messages[-1]["tool_call_id"] == "b":
            assert tool_choice == "auto"
            return tool_request(room_call(3, "c"))
        assert tool_choice == "none"
        replies = [m for m in messages if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in replies] == ["a", "b", "c"]
        assert [json.loads(m["content"])["seats"] for m in replies] == [30] * 3
        return {"content": "30 个座位"}

    monkeypatch.setattr(room_tools, "execute", count)
    for _ in range(2):
        assert run_with_tools([], repeat, tools=room_tools) == "30 个座位"
    assert executions == ["room_capacity", "room_capacity"]
    assert caplog.text.count("[Tool Cache]") == 4


def test_mixed_batch_with_a_new_query_can_continue(room_tools):
    def request(messages, tool_choice):
        assert tool_choice == "auto"
        if not messages:
            return tool_request(room_call(3, "a"))
        if messages[-1]["tool_call_id"] == "a":
            return tool_request(room_call(3, "b"), room_call(2, "c"))
        assert json.loads(messages[-1]["content"])["seats"] == 20
        return {"content": "2 号教室合适"}

    assert run_with_tools([], request, tools=room_tools) == "2 号教室合适"


def test_trace_hides_rejected_input(room_tools, caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    result = room_tools.execute("room_capacity", '{"building":1,"room":"私人信息"}').content
    assert "error" in json.loads(result)
    assert "参数校验失败" in caplog.text
    assert "私人信息" not in caplog.text


def test_model_can_correct_bad_arguments(room_tools):
    def fake_request(messages, tool_choice):
        if not messages:
            return tool_request(room_call(0, "bad"))
        result = json.loads(messages[-1]["content"])
        if messages[-1]["tool_call_id"] == "bad":
            assert "error" in result
            assert tool_choice == "auto"
            return tool_request(room_call(1, "fixed"))
        assert result["seats"] == 10
        return {"content": "10 个座位"}

    assert run_with_tools([], fake_request, tools=room_tools) == "10 个座位"


def test_negative_budget():
    with pytest.raises(ValueError, match="负数"):
        run_with_tools([], pytest.fail, max_tool_rounds=-1)


def test_limit_does_not_execute_extra_calls_or_record_failed_turn(room_tools, monkeypatch):
    modes = []
    executions = []

    def stubborn_model(messages, tool_choice):
        modes.append(tool_choice)
        # 每轮用不同参数，单独验证轮数限制，避免触发相同查询的提前结束。
        return tool_request(room_call(len(modes)))

    execute = room_tools.execute

    def record_execution(name, arguments):
        executions.append(name)
        return execute(name, arguments)

    monkeypatch.setattr(room_tools, "execute", record_execution)
    agent = CampusAgent(
        generate=lambda messages: run_with_tools(
            messages, stubborn_model, tools=room_tools, max_tool_rounds=3
        )
    )
    with pytest.raises(AgentLoopError, match="轮数上限"):
        agent.chat("一直查")
    assert modes == ["auto", "auto", "auto", "none"]
    assert executions == ["room_capacity"] * 3
    assert agent.turn_count == 0


@pytest.mark.parametrize("rounds, expected", [(0, "none"), (3, "auto")])
def test_direct_answer(room_tools, rounds, expected):
    modes = []

    def fake_request(messages, tool_choice):
        modes.append(tool_choice)
        return {"content": "  你好  "}

    assert run_with_tools([], fake_request, tools=room_tools, max_tool_rounds=rounds) == "你好"
    assert modes == [expected]


@pytest.mark.parametrize(
    "reply, reason",
    [
        ({"content": " "}, "最终文本"),
        ({"tool_calls": "invalid"}, "列表无效"),
        (tool_request(room_call(1), {"id": "bad"}), "格式无效"),
        (tool_request(room_call(1), room_call(2)), "重复"),
        (
            tool_request(
                room_call(1),
                {**room_call(2, "b"), "function": {"name": "not_registered", "arguments": "{}"}},
            ),
            "未注册",
        ),
        (tool_request(*(room_call(1, str(i)) for i in range(5))), "超过 4 次"),
    ],
)
def test_reject_invalid_reply_before_running_any_tool(room_tools, reply, reason, monkeypatch):
    monkeypatch.setattr(room_tools, "execute", lambda *_: pytest.fail("不应执行工具"))
    with pytest.raises(AgentLoopError, match=reason):
        run_with_tools([], lambda messages, tool_choice: reply, tools=room_tools)
