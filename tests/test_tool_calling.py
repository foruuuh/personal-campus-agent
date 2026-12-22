import json
import logging

import pytest

from app.agent import CampusAgent
from app.tool_calling import AgentLoopError, registry, run_with_tools


def study_call(sessions, call_id="call_1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "study_time",
            "arguments": json.dumps(
                {
                    "sessions": sessions,
                    "focus_minutes": 45,
                    "break_minutes": 10,
                }
            ),
        },
    }


def tool_request(*calls):
    return {"role": "assistant", "tool_calls": list(calls)}


def test_study_call():
    def fake_request(messages, tool_choice):
        if tool_choice == "auto":
            return tool_request(study_call(3))

        assert tool_choice == "none"

        assert messages[-2]["tool_calls"][0]["id"] == "call_1"

        result = messages[-1]

        assert result["role"] == "tool"
        assert result["tool_call_id"] == "call_1"

        assert json.loads(result["content"]) == {"study": 135, "rest": 20, "total": 155}

        return {"role": "assistant", "content": "共 155 分钟"}

    messages = [{"role": "user", "content": "学习3段，每段45分钟，段间休息10分钟"}]

    answer = run_with_tools(messages, fake_request, max_tool_rounds=1)

    assert answer == "共 155 分钟"


def test_replan_and_remember_only_the_final_answer(caplog):
    """第二次工具调用取决于第一次的真实计算结果。"""
    caplog.set_level(logging.INFO, logger="campus.trace")
    requests = []

    def fake_request(messages, tool_choice):
        requests.append((tool_choice, messages))
        if messages[-1]["role"] == "user":
            if messages[-1]["content"] == "还记得吗？":
                return {"content": "记得"}
            return tool_request(study_call(3, "first"))

        totals = [json.loads(m["content"])["total"] for m in messages if m["role"] == "tool"]
        if totals[-1] > 120:
            assert tool_choice == "auto"
            return tool_request(study_call(2, "second"))

        assert totals == [155, 100]
        assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["first", "second"]
        return {"content": "学 2 段，共 100 分钟"}

    agent = CampusAgent(generate=lambda messages: run_with_tools(messages, fake_request))
    question = "只有 120 分钟，先试 3 段，超时就试 2 段，每段 45 分钟，间隔 10 分钟"
    answer = agent.chat(question)
    assert answer == "学 2 段，共 100 分钟"
    assert agent.turn_count == 1
    assert [mode for mode, _ in requests] == ["auto"] * 3
    assert [len(messages) for _, messages in requests] == [2, 4, 6]
    assert [r.getMessage() for r in caplog.records if r.name == "campus.trace"] == [
        "\n[Agent Loop] 第 1 次模型请求",
        "\n[Tool Call] study_time",
        '[Arguments] {"sessions":3,"focus_minutes":45,"break_minutes":10}',
        '[Tool Result] {"study":135,"rest":20,"total":155}',
        "\n[Agent Loop] 第 2 次模型请求",
        "\n[Tool Call] study_time",
        '[Arguments] {"sessions":2,"focus_minutes":45,"break_minutes":10}',
        '[Tool Result] {"study":90,"rest":10,"total":100}',
        "\n[Agent Loop] 第 3 次模型请求",
    ]

    agent.chat("还记得吗？")
    assert requests[-1][1][1:] == [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer},
        {"role": "user", "content": "还记得吗？"},
    ]


def test_batch_pairs_each_result_with_its_call():
    original = [{"role": "user", "content": "比较两种安排"}]
    batch = tool_request(study_call(3, "a"), study_call(5, "b"))

    def fake_request(messages, tool_choice):
        if messages[-1]["role"] == "user":
            return batch
        assert messages[1] == batch
        assert [(m["tool_call_id"], json.loads(m["content"])["total"]) for m in messages[2:]] == [
            ("a", 155),
            ("b", 265),
        ]
        return {"content": "比较完成"}

    assert run_with_tools(original, fake_request) == "比较完成"
    assert len(original) == 1


def test_repeat_calls_reuse_one_result_per_question_and_keep_ids(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    execute = registry.execute
    executions = []

    def count(name, arguments):
        executions.append(name)
        return execute(name, arguments)

    def repeat(messages, tool_choice):
        if not messages:
            other = study_call(3, "b")
            other["function"]["arguments"] = '{"break_minutes":10,"focus_minutes":45,"sessions":3}'
            return tool_request(study_call(3, "a"), other)
        if messages[-1]["tool_call_id"] == "b":
            assert tool_choice == "auto"
            return tool_request(study_call(3, "c"))
        assert tool_choice == "none"
        replies = [m for m in messages if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in replies] == ["a", "b", "c"]
        assert [json.loads(m["content"])["total"] for m in replies] == [155] * 3
        return {"content": "155 分钟"}

    monkeypatch.setattr(registry, "execute", count)
    for _ in range(2):
        assert run_with_tools([], repeat) == "155 分钟"
    assert executions == ["study_time", "study_time"]
    assert caplog.text.count("[Tool Cache]") == 4


def test_mixed_batch_with_a_new_calculation_can_continue():
    def request(messages, tool_choice):
        assert tool_choice == "auto"
        if not messages:
            return tool_request(study_call(3, "a"))
        if messages[-1]["tool_call_id"] == "a":
            return tool_request(study_call(3, "b"), study_call(2, "c"))
        assert json.loads(messages[-1]["content"])["total"] == 100
        return {"content": "两段合适"}

    assert run_with_tools([], request) == "两段合适"


def test_trace_hides_rejected_input(caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    result = registry.execute("study_time", '{"sessions":"私人信息"}')
    assert "error" in json.loads(result)
    assert "参数校验失败" in caplog.text
    assert "私人信息" not in caplog.text


def test_model_can_correct_bad_arguments():
    def fake_request(messages, tool_choice):
        if not messages:
            return tool_request(study_call(0, "bad"))
        result = json.loads(messages[-1]["content"])
        if messages[-1]["tool_call_id"] == "bad":
            assert "error" in result
            assert tool_choice == "auto"
            return tool_request(study_call(1, "fixed"))
        assert result["total"] == 45
        return {"content": "45 分钟"}

    assert run_with_tools([], fake_request) == "45 分钟"


def test_negative_budget():
    with pytest.raises(ValueError, match="负数"):
        run_with_tools([], pytest.fail, max_tool_rounds=-1)


def test_limit_does_not_execute_extra_calls_or_record_failed_turn(monkeypatch):
    modes = []
    executions = []

    def stubborn_model(messages, tool_choice):
        modes.append(tool_choice)
        # 每轮用不同参数，单独验证轮数限制，避免触发相同计算的提前结束。
        return tool_request(study_call(len(modes)))

    def record_execution(name, arguments):
        executions.append(name)
        return "{}"

    monkeypatch.setattr(registry, "execute", record_execution)
    agent = CampusAgent(generate=lambda messages: run_with_tools(messages, stubborn_model))
    with pytest.raises(AgentLoopError, match="轮数上限"):
        agent.chat("一直算")
    assert modes == ["auto", "auto", "auto", "none"]
    assert executions == ["study_time"] * 3
    assert agent.turn_count == 0


@pytest.mark.parametrize("rounds, expected", [(0, "none"), (3, "auto")])
def test_direct_answer(rounds, expected):
    modes = []

    def fake_request(messages, tool_choice):
        modes.append(tool_choice)
        return {"content": "  你好  "}

    assert run_with_tools([], fake_request, max_tool_rounds=rounds) == "你好"
    assert modes == [expected]


@pytest.mark.parametrize(
    "reply, reason",
    [
        ({"content": " "}, "最终文本"),
        ({"tool_calls": "invalid"}, "列表无效"),
        (tool_request(study_call(1), {"id": "bad"}), "格式无效"),
        (tool_request(study_call(1), study_call(2)), "重复"),
        (
            tool_request(
                study_call(1),
                {**study_call(2, "b"), "function": {"name": "not_registered", "arguments": "{}"}},
            ),
            "未注册",
        ),
        (tool_request(*(study_call(1, str(i)) for i in range(5))), "超过 4 次"),
    ],
)
def test_reject_invalid_reply_before_running_any_tool(reply, reason, monkeypatch):
    monkeypatch.setattr(registry, "execute", lambda *_: pytest.fail("不应执行工具"))
    with pytest.raises(AgentLoopError, match=reason):
        run_with_tools([], lambda messages, tool_choice: reply)
