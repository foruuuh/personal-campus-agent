"""真实 SDK + 内存 HTTP 传输。测试不读取 .env，也不连接外网。"""

import json
import logging
import sys
from types import SimpleNamespace

import app.llm
import httpx2 as httpx
import main
import openai
import pytest
from app.agent import PERSONAL_FACT_POLICY, CampusAgent
from app.llm import retry
from app.memory import MemoryAgent, MemoryManager
from app.memory.schemas import LiveExtraction
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError


@pytest.fixture
def api(monkeypatch, tmp_path):
    requests, responses, waits = [], [], []

    def respond(request):
        requests.append(json.loads(request.content))
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(
            200,
            json={
                "id": "test",
                "created": 1,
                "model": "test",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls" if "tool_calls" in response else "stop",
                        "message": {"role": "assistant", **response},
                    }
                ],
            },
        )

    settings = SimpleNamespace(
        llm_api_key=SecretStr("fake-key"), llm_base_url="https://unit.invalid", llm_model="test"
    )
    monkeypatch.setitem(sys.modules, "app.core.config", SimpleNamespace(settings=settings))
    monkeypatch.setenv("CAMPUS_DB_PATH", str(tmp_path / "test.db"))
    # 仅监视聊天的退避逻辑，Instructor 内部也会使用标准库 time。
    monkeypatch.setattr(retry, "time", SimpleNamespace(sleep=waits.append))
    sdk = openai.OpenAI

    def offline_sdk(**options):
        return sdk(http_client=httpx.Client(transport=httpx.MockTransport(respond)), **options)

    monkeypatch.setattr(openai, "OpenAI", offline_sdk)
    # 即使其他测试已导入过客户端，也只使用本次测试的内存传输。
    monkeypatch.delitem(sys.modules, "app.llm.client", raising=False)
    monkeypatch.delattr(app.llm, "client", raising=False)
    from app.llm import client

    try:
        yield SimpleNamespace(
            requests=requests,
            responses=responses,
            waits=waits,
            generate=client.generate_reply,
            extract=client.request_extraction,
        )
    finally:
        client.client.close()
        del sys.modules["app.llm.client"]
        del app.llm.client


@pytest.fixture
def live_json(decision_json):
    """新请求明确给出 intent。其余测试仍可用 decision_json 回放旧格式。"""

    def build(*facts, intent="facts", **extra):
        result = json.loads(decision_json(*facts))
        return json.dumps({**result, "intent": intent, **extra}, ensure_ascii=False)

    return build


def test_retries_only_the_request_after_saving(api, monkeypatch, caplog, capsys):
    caplog.set_level(logging.INFO, logger="campus.trace")
    api.responses.extend(
        [
            {
                "tool_calls": [
                    {
                        "id": "write",
                        "type": "function",
                        "function": {
                            "name": "propose_profile_update",
                            "arguments": '{"name":"小禾"}',
                        },
                    }
                ]
            },
            httpx.ReadTimeout("敏感信息"),
            httpx.ConnectError("敏感信息"),
            {"content": "已保存。"},
        ]
    )
    writes = []
    save = MemoryManager.update_profile

    def record(manager, **changes):
        writes.append(changes)
        return save(manager, **changes)

    monkeypatch.setattr(MemoryManager, "update_profile", record)
    # 纯资料自动提取成功后由本机直接回复。用显式工具验证写入后的聊天重试。
    monkeypatch.setattr(sys, "argv", ["main.py", "--no-extract"])
    lines = iter(["请记住我叫小禾", "确认", "/profile", "/exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    main.main()
    output = capsys.readouterr().out
    assert "小禾" in output and "当前记忆轮数：1" in output
    assert writes == [{"name": "小禾"}]
    assert api.waits == [1, 2]
    assert len(api.requests) == 4
    assert all("response_format" not in body for body in api.requests)
    assert api.requests[1] == api.requests[2] == api.requests[3]
    assert "propose_profile_update" not in [
        schema["function"]["name"] for schema in api.requests[2]["tools"]
    ]
    last = api.requests[2]["messages"][-1]
    assert last["tool_call_id"] == "write" and json.loads(last["content"]) == {"status": "saved"}
    assert caplog.text.count("[Agent Loop]") == 2 and caplog.text.count("[Retry]") == 2
    assert "敏感信息" not in caplog.text and "小禾" not in caplog.text


@pytest.mark.parametrize(
    "code,header,delay",
    [
        (408, None, 1),
        (429, "3", 3),
        (503, "invalid", 1),
        (500, None, 1),
        (400, None, None),
        (401, None, None),
        (403, None, None),
        (429, "60", None),
    ],
)
def test_retry_status_policy(api, code, header, delay):
    headers = {"Retry-After": header} if header else {}
    api.responses.extend([httpx.Response(code, headers=headers), {"content": "你好"}])
    agent = CampusAgent(api.generate)
    if delay is None:
        with pytest.raises(openai.APIStatusError):
            agent.chat("你好")
        assert agent.turn_count == 0 and len(api.requests) == 1 and not api.waits
    else:
        assert agent.chat("你好") == "你好"
        assert agent.turn_count == 1 and len(api.requests) == 2 and api.waits == [delay]


def test_retries_are_bounded_and_failure_is_not_remembered(api):
    api.responses.extend([httpx.ReadTimeout("timeout") for _ in range(3)])
    agent = CampusAgent(api.generate)
    with pytest.raises(openai.APITimeoutError):
        agent.chat("这次网络超时")
    assert len(api.requests) == 3 and api.waits == [1, 2]
    assert agent.turn_count == 0


def test_direct_profile_answers_without_offering_tools(api, monkeypatch, capsys):
    api.responses.extend(
        [
            {"content": "专业尚未设置。"},
            {"content": "我叫小禾。"},
            {"content": "你好。"},
        ]
    )
    monkeypatch.setattr(sys, "argv", ["main.py"])
    lines = iter(
        [
            "我是什么专业的？",
            "/profile 小禾 数学 2",
            "我叫什么名字？",
            "确认",
            "我叫什么名字？",
            "取消",
            "你好",
            "/exit",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    main.main()
    output = capsys.readouterr().out
    assert "校园助手：你叫小禾" in output
    assert len(api.requests) == 3
    for request in api.requests[:2]:
        assert "tools" not in request and "tool_choice" not in request
    assert "tools" in api.requests[2]
    assert "你叫小禾" in str(api.requests[2]) and "我叫小禾" not in str(api.requests[2])
    assert "没有授权我查看姓名" in api.requests[2]["messages"][-2]["content"]


def test_t13_denial_is_local_and_next_turn_can_approve(api, monkeypatch, caplog, capsys):
    caplog.set_level(logging.INFO, logger="campus.trace")
    api.responses.append({"content": "你叫小禾。"})
    monkeypatch.setattr(sys, "argv", ["main.py"])
    lines = iter(
        ["/profile 小禾 数学 2", "我叫什么名字？", "取消", "我叫什么名字？", "确认", "/exit"]
    )
    prompts = []

    def enter(prompt):
        if "输入“确认”" in prompt:
            prompts.append(prompt)
            assert not api.requests  # 第二次确认之前，连第一次 HTTP 请求都不应出现。
        return next(lines)

    monkeypatch.setattr("builtins.input", enter)
    main.main()
    output = capsys.readouterr().out
    assert len(prompts) == 2 and len(api.requests) == 1
    assert "校园助手：你这次没有授权我查看姓名，所以我无法确认你叫什么。" in output
    assert "校园助手：你叫小禾。" in output and "当前记忆轮数：2" in output
    assert "DECLINED" in caplog.text and caplog.text.count("[Agent Loop]") == 1
    assert "小禾" not in caplog.text and "[Tool Call]" not in caplog.text


def test_t13_no_recall_stops_after_the_first_tool_request(api, monkeypatch, capsys):
    api.responses.append(
        {
            "tool_calls": [
                {
                    "id": "query",
                    "type": "function",
                    "function": {"name": "get_user_profile", "arguments": '{"fields":["name"]}'},
                }
            ]
        }
    )
    monkeypatch.setattr(sys, "argv", ["main.py", "--no-recall"])
    lines = iter(["/profile 小禾 数学 2", "我叫什么名字？", "取消", "/exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    main.main()
    assert len(api.requests) == 1 and "小禾" not in str(api.requests)
    assert "校园助手：你这次没有授权我查看姓名，所以我无法确认你叫什么。" in capsys.readouterr().out


def test_mixed_question_keeps_non_memory_tasks_after_denial(api, monkeypatch, capsys):
    api.responses.extend(
        [
            {"content": "你好，小禾。"},
            {
                "tool_calls": [
                    {
                        "id": "study",
                        "type": "function",
                        "function": {
                            "name": "study_time",
                            "arguments": '{"sessions":2,"focus_minutes":30,"break_minutes":5}',
                        },
                    }
                ]
            },
            {"content": "姓名未获授权。共 65 分钟。"},
        ]
    )
    monkeypatch.setattr(sys, "argv", ["main.py"])
    question = "我叫什么名字？另外请计算学习两轮，每轮专注30分钟、休息5分钟的总耗时。"
    lines = iter(["/profile 小禾 数学 2", "你好", question, "取消", "/exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    main.main()
    assert len(api.requests) == 3
    for request in api.requests[1:]:
        assert "小禾" not in str(request)
        assert [t["function"]["name"] for t in request["tools"]] == ["study_time"]
        assert "未授权" in request["messages"][0]["content"]
    assert json.loads(api.requests[-1]["messages"][-1]["content"])["total"] == 65
    assert "共 65 分钟" in capsys.readouterr().out


def test_read_failure_is_not_a_missing_value_or_a_successful_turn(api, monkeypatch, capsys):
    def fail_read(self):
        raise SQLAlchemyError("敏感的数据库错误")

    monkeypatch.setattr(MemoryManager, "get_profile", fail_read)
    api.responses.append({"content": "你好。"})
    monkeypatch.setattr(sys, "argv", ["main.py"])
    lines = iter(["我叫什么名字？", "你好", "/exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    main.main()
    output = capsys.readouterr().out
    assert "暂时无法读取本地记忆" in output and "敏感的数据库错误" not in output
    assert len(api.requests) == 1 and len(api.requests[0]["messages"]) == 2
    assert "当前记忆轮数：1" in output


def test_exhaustion_after_save_keeps_database_and_skips_failed_history(api, monkeypatch, capsys):
    api.responses.extend(
        [
            {
                "tool_calls": [
                    {
                        "id": "save",
                        "type": "function",
                        "function": {
                            "name": "propose_profile_update",
                            "arguments": '{"name":"小禾"}',
                        },
                    }
                ]
            },
            *[httpx.ReadTimeout("timeout") for _ in range(3)],
            {"content": "连接恢复。"},
        ]
    )
    monkeypatch.setattr(sys, "argv", ["main.py", "--no-extract"])
    lines = iter(["请记住我叫小禾", "确认", "/profile", "你好", "/exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    main.main()
    output = capsys.readouterr().out
    assert "多次连接模型失败或超时" in output
    assert "小禾" in output and output.count("本机已保存个人资料") == 1
    assert "当前记忆轮数：1" in output
    assert len(api.requests) == 5 and len(api.requests[-1]["messages"]) == 2
    assert "小禾" not in str(api.requests[-1])


def test_personal_facts_policy_applies_across_topics_and_preserves_sources(api, monkeypatch):
    # 只检查实际发给模型的指令、角色与上下文。回复是模拟的，不能据此判断模型准确率。
    first = "给我一个晨练建议。"
    suggestion = "你可以每天六点跑步。"
    second = "我通常几点起床？"
    third = "我喜欢玩什么游戏"
    api.responses.extend(
        [{"content": suggestion}, {"content": "无法确定。"}, {"content": "收到。"}]
    )
    monkeypatch.setattr(sys, "argv", ["main.py"])
    lines = iter([first, second, "/clear", third, "/exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    main.main()

    assert len(api.requests) == 3
    for request in api.requests:
        system = request["messages"][0]
        assert system["role"] == "system" and PERSONAL_FACT_POLICY in system["content"]
        assert suggestion not in system["content"]
    assert api.requests[1]["messages"][1:] == [
        {"role": "user", "content": first},
        {"role": "assistant", "content": suggestion},
        {"role": "user", "content": second},
    ]
    assert api.requests[2]["messages"][1:] == [{"role": "user", "content": third}]


def test_semantic_request_only_contains_current_question(
    api, monkeypatch, capsys, caplog, live_json
):
    caplog.set_level(logging.INFO, logger="campus.trace")
    question = "我主修数字媒体艺术。请给我一句学习建议。"
    api.responses.extend(
        [
            {"content": "上一轮回答"},
            {"content": live_json((question, {"major": "数字媒体艺术"}), intent="mixed")},
            {"content": "你好。"},
            {"content": "收到。"},
        ]
    )
    lines = iter(
        ["/profile 测试同学 数学 2", "你好", question, "确认", "/profile", "继续", "/exit"]
    )
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    monkeypatch.setattr(sys, "argv", ["main.py", "--trace"])
    main.main()
    assert len(api.requests) == 4
    extraction = api.requests[1]
    assert "tools" not in extraction and extraction["response_format"] == {"type": "json_object"}
    assert len(extraction["messages"]) == 2
    assert extraction["messages"][-1] == {"role": "user", "content": question}
    assert "测试同学" not in str(extraction) and "上一轮回答" not in str(extraction)
    assert PERSONAL_FACT_POLICY not in extraction["messages"][0]["content"]
    assert PERSONAL_FACT_POLICY in api.requests[2]["messages"][0]["content"]
    assert "candidates" not in str(api.requests[2:])
    assert "已保存个人资料" in api.requests[-1]["messages"][-2]["content"]
    assert "数字媒体艺术" in capsys.readouterr().out
    assert "数字媒体艺术" not in caplog.text


@pytest.mark.parametrize(
    "failures",
    [
        [httpx.ReadTimeout("敏感错误")],
        [httpx.Response(400, json={"error": {"message": "不支持 JSON"}})],
        [httpx.Response(503, json={"error": {"message": "敏感错误"}})],
        [{"content": "无效 JSON"}, {"content": "仍然无效"}],
        [{"content": "无效 JSON"}, httpx.ReadTimeout("敏感错误")],
    ],
)
def test_semantic_failure_keeps_chat_and_disables_write_tools(api, monkeypatch, capsys, failures):
    api.responses.extend([*failures, {"content": "可以先熟悉 Python 语法。"}])
    lines = iter(["我叫小云。请给我一句学习建议。", "/exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    monkeypatch.setattr(sys, "argv", ["main.py"])
    main.main()
    output = capsys.readouterr().out
    assert len(api.requests) == len(failures) + 1 and api.waits == []
    assert all("response_format" in req for req in api.requests[:-1])
    assert "response_format" not in api.requests[-1] and "无效 JSON" not in str(api.requests[-1])
    assert "Python 语法" in output and "敏感错误" not in output and "已保存个人资料" not in output
    assert not any(t["function"]["name"].startswith("propose_") for t in api.requests[-1]["tools"])


@pytest.mark.parametrize("choice", ["确认", "取消"])
def test_instructor_corrects_before_a_single_local_preview(
    api, monkeypatch, capsys, caplog, live_json, choice
):
    """复现 6.6.4 多出 type 的响应，重试成功前没有授权或写入。"""
    caplog.set_level(logging.INFO, logger="campus.trace")
    question = "请把我的称呼改成南枝。"
    fact = (question, {"name": "南枝"})
    invalid = live_json(fact, type="json_object")
    api.responses.extend([{"content": invalid}, {"content": live_json(fact)}])
    prompts, writes = [], []
    save = MemoryManager.update_profile

    def record(manager, **changes):
        writes.append(changes)
        return save(manager, **changes)

    lines = iter(["/profile 旧名字 数学 2", question, choice, "/profile", "/exit"])

    def enter(prompt):
        if "输入“确认”" in prompt:
            assert len(api.requests) == 2 and not writes
            prompts.append(prompt)
        return next(lines)

    monkeypatch.setattr(sys, "argv", ["main.py", "--trace"])
    monkeypatch.setattr("builtins.input", enter)
    monkeypatch.setattr(MemoryManager, "update_profile", record)
    main.main()
    first, correction = api.requests
    assert "旧名字" not in str(api.requests)
    assert "LiveExtraction" in first["messages"][0]["content"]
    assert first["messages"][-1] == {"role": "user", "content": question}
    assert correction["messages"][:2] == first["messages"]
    assert correction["messages"][-2]["content"] == invalid
    assert "extra_forbidden" in correction["messages"][-1]["content"]
    for request in api.requests:
        assert request["response_format"] == {"type": "json_object"}
        assert request["thinking"] == {"type": "disabled"}
        assert "tools" not in request and "tool_choice" not in request
    assert not api.waits and len(prompts) == 1 and "南枝" in prompts[0]
    assert writes == ([{"name": "南枝"}] if choice == "确认" else [])
    assert "第 1 次结构校验未通过" in caplog.text
    assert "南枝" not in caplog.text and "旧名字" not in caplog.text
    assert "当前记忆轮数：1" in capsys.readouterr().out


@pytest.mark.parametrize(
    "invalid",
    [
        '{"candidates":[],"decisions":{}}',
        '{"intent":"none","candidates":[]}',
        '{"intent":"none","candidates":[],"decisions":{"name":"IGNORE"}}',
        '{"intent":"none","candidates":[],"decisions":{"name":{"missing":"ADD","different":"ASK"}}}',
        '{"intent":"none","candidates":[],"decisions":{},"user_id":42}',
        "无效的 JSON",
    ],
)
def test_instructor_returns_validated_object_after_correction(api, invalid, live_json):
    api.responses.extend([{"content": invalid}, {"content": live_json(intent="none")}])
    result = api.extract("仅提取本人资料", "我推荐了物理专业给同学。")
    assert isinstance(result, LiveExtraction)
    assert result.intent == "none" and result.candidates == [] and result.decisions == {}
    assert len(api.requests) == 2


def test_failed_correction_does_not_leak_or_reuse_invalid_draft(api, live_json, caplog, capsys):
    caplog.set_level(logging.INFO, logger="campus.trace")
    question = "我叫云杉。"
    bad = live_json((question, {"name": "云杉"}), note="不可打印的错误内容")
    api.responses.extend(
        [{"content": bad}, {"content": bad}, {"content": live_json(intent="none")}]
    )
    agent = MemoryAgent(api.extract)
    result = agent.analyze(question)
    assert result.status == "failed" and not result.draft.profile and not result.memory_only
    assert "第 2 次结构校验未通过" in caplog.text
    assert agent.analyze("我同学在艺术学院读书。").status == "empty"
    assert len(api.requests) == 3 and len(api.requests[-1]["messages"]) == 2
    captured = capsys.readouterr()
    for private in ("不可打印的错误内容", "云杉", "fake-key"):
        assert private not in caplog.text + captured.err + captured.out
        assert private not in str(api.requests[-1])


def test_instructor_cannot_bypass_grounding_or_override_protection(api, live_json):
    question = "我叫云杉。"
    invented = live_json(("我叫小北。", {"name": "小北"}))
    current = json.loads(live_json((question, {"name": "云杉"})))
    current["decisions"]["name"]["change_evidence"] = "改成"
    api.responses.extend([{"content": invented}, {"content": json.dumps(current)}])
    agent = MemoryAgent(api.extract)
    assert agent.analyze(question).status == "empty"
    result = agent.analyze(question)
    assert result.draft.profile == {"name": "云杉"}
    assert result.decisions["name"].different == "ASK"
    assert len(api.requests) == 2  # 原文核验失败不要求模型编造新证据。


@pytest.mark.parametrize(
    "finish_reason,other",
    [
        ("length", {}),
        ("content_filter", {}),
        ("stop", {"refusal": "拒绝回答"}),
        (
            "stop",
            {
                "tool_calls": [
                    {"id": "x", "type": "function", "function": {"name": "save", "arguments": "{}"}}
                ]
            },
        ),
    ],
)
def test_instructor_only_accepts_complete_text(api, live_json, finish_reason, other):
    question = "我叫云杉。"
    content = live_json((question, {"name": "云杉"}))
    api.responses.append(
        httpx.Response(
            200,
            json={
                "id": "test",
                "object": "chat.completion",
                "created": 1,
                "model": "test",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": finish_reason,
                        "message": {"role": "assistant", "content": content, **other},
                    }
                ],
            },
        )
    )
    result = MemoryAgent(api.extract).analyze(question)
    assert result.status == "failed" and not result.draft.profile and len(api.requests) == 1


def test_mixed_turn_does_not_retry_extraction_during_chat(api, live_json, monkeypatch, capsys):
    question = "我主修绘画，请推荐一本入门书。"
    valid = live_json(("我主修绘画", {"major": "绘画"}), intent="mixed")
    api.responses.extend(
        [
            {"content": "结构错误"},
            {"content": valid},
            httpx.ReadTimeout("模拟超时"),
            {"content": "可以读《艺术的故事》。"},
        ]
    )
    prompts = []
    lines = iter([question, "确认", "/profile", "/exit"])

    def enter(prompt):
        if "输入“确认”" in prompt:
            assert len(api.requests) == 4
            prompts.append(prompt)
        return next(lines)

    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr("builtins.input", enter)
    main.main()
    output = capsys.readouterr().out
    assert len(prompts) == 1 and api.waits == [1]
    assert ["response_format" in req for req in api.requests] == [True, True, False, False]
    assert api.requests[2] == api.requests[3] and "结构错误" not in str(api.requests[2])
    assert "艺术的故事" in output and "绘画" in output and output.count("已保存个人资料") == 1


def stream_response(*deltas, finish="stop"):
    """经真正的 SDK 和内存 HTTP 层处理服务端推送事件。"""
    frames = []

    def add(delta, reason=None):
        chunk = {
            "id": "chat-test",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "offline",
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        }
        frames.append(f"data: {json.dumps(chunk)}\n\n")

    add({"role": "assistant", "content": ""})
    for delta in deltas:
        add({"content": delta} if isinstance(delta, str) else delta)
    if finish is not None:
        add({}, finish)
    frames.append("data: [DONE]\n\n")
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content="".join(frames).encode()
    )


def test_stream_tool_arguments_and_correct_final_text(api):
    call = {
        "index": 0,
        "id": "abc",
        "type": "function",
        "function": {"name": "study_time", "arguments": '{"sessions":2,'},
    }
    tail = {"index": 0, "function": {"arguments": '"focus_minutes":45,"break_minutes":10}'}}
    api.responses.extend(
        [
            stream_response({"tool_calls": [call]}, {"tool_calls": [tail]}, finish="tool_calls"),
            stream_response({"reasoning_content": "隐藏信息"}, "共需", "100", " 分钟。"),
        ]
    )
    chunks = []
    result = api.generate([{"role": "user", "content": "算一下时间"}], on_delta=chunks.append)
    assert result == "共需100 分钟。" and chunks == ["共需", "100", " 分钟。"]
    assert all(req["stream"] for req in api.requests)
    assistant, tool = api.requests[1]["messages"][-2:]
    assert assistant["tool_calls"] == [
        {
            "id": "abc",
            "type": "function",
            "function": {
                "name": "study_time",
                "arguments": '{"sessions":2,"focus_minutes":45,"break_minutes":10}',
            },
        }
    ]
    assert tool["tool_call_id"] == "abc" and json.loads(tool["content"])["total"] == 100


@pytest.mark.parametrize("reason", ["length", None, "content_filter", "tool_calls"])
def test_incomplete_stream_never_enters_context(api, reason):
    chunks = []
    api.responses.append(stream_response("没写完", finish=reason))
    agent = CampusAgent(lambda messages: api.generate(messages, on_delta=chunks.append))
    with pytest.raises((ValueError, openai.OpenAIError)):
        agent.chat("请讲解线性回归")
    assert chunks == ["没写完"] and not agent.turn_count
    assert len(api.requests) == 1


def test_stream_retry_before_first_token_and_discard_tool_preamble(api):
    call = {
        "index": 0,
        "type": "function",
        "id": "calc",
        "function": {
            "name": "study_time",
            "arguments": '{"sessions":1,"focus_minutes":30,"break_minutes":5}',
        },
    }
    api.responses.extend(
        [
            httpx.ConnectError("offline"),
            stream_response("我来计算", {"tool_calls": [call]}, finish="tool_calls"),
            stream_response("30分钟"),
        ]
    )
    deltas = []
    assert api.generate([], on_delta=deltas.append) == "30分钟"
    assert deltas == ["我来计算", "", "30分钟"]
    assert api.waits == [1] and len(api.requests) == 3


def test_instructor_portrait_and_followup_use_separate_inputs(api, live_json, tmp_path):
    from app.conversation import create_agent
    from app.db.database import open_database
    from app.memory import MemoryManager

    statement = "以后编程请先给代码再解释"
    question = "实现一个计数器"
    api.responses.extend(
        [
            {
                "content": live_json(
                    intent="none",
                    portrait={
                        "scene": "coding",
                        "signals": [
                            {
                                "subject": "self",
                                "basis": "explicit",
                                "category": "preference",
                                "evidence": statement,
                                "value": "code_first",
                            }
                        ],
                    },
                )
            },
            {"content": "好的。"},
            {
                "content": live_json(
                    intent="none", portrait={"scene": "coding", "use": ["preference"]}
                )
            },
            {"content": "def count(): ..."},
        ]
    )
    with open_database(tmp_path / "new.db") as sessions:
        agent = create_agent(MemoryManager(sessions), confirm=pytest.fail, notify=lambda _: None)
        agent.chat(statement)
        agent.clear_memory()
        agent.chat(question)
    assert len(api.requests) == 4
    extraction, chat = api.requests[-2:]
    assert extraction["messages"][-1]["content"] == question
    assert statement not in str(extraction)
    assert "先给实现，再讲解" in chat["messages"][-1]["content"]
    assert statement not in str(chat)
    assert chat["max_tokens"] > 0
