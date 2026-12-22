"""显式运行的 nanobot 0.5.1 实验。仅用于离线回放，不会被默认 pytest 收集。"""

import asyncio
import json
from functools import partial
from unittest.mock import Mock

import pytest
from app.db.tasks import TaskDraft
from app.tool_calling import build_registry, run_with_tools
from nanobot.agent.hook import AgentHook
from nanobot.agent.runner import AgentRunner, AgentRunSpec
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from nanobot.utils.llm_runtime import LLMRuntime

from .test_scenarios import TestAgentBaseline as _Scenarios
from .test_scenarios import call, results


class ReplayProvider(LLMProvider):
    """让真实 Runner 使用校园助手的请求函数。HTTP 仍由 api fixture 拦截。"""

    def __init__(self, request):
        super().__init__(provider_name="campus-offline")
        self.request = request

    def get_default_model(self):
        return "test"

    async def chat(self, messages, tools=None, **kwargs):
        reply = self.request(messages, tool_choice="auto" if tools else "none")
        calls = [
            ToolCallRequest(
                id=item["id"],
                name=item["function"]["name"],
                arguments=json.loads(item["function"]["arguments"]),
            )
            for item in reply.get("tool_calls", [])
        ]
        return LLMResponse(
            content=reply.get("content"),
            tool_calls=calls,
            finish_reason="tool_calls" if calls else "stop",
        )


class CampusTool(Tool):
    def __init__(self, registry, schema):
        self.registry = registry
        self.schema = schema

    @property
    def name(self):
        return self.schema["name"]

    @property
    def description(self):
        return self.schema["description"]

    @property
    def parameters(self):
        return self.schema["parameters"]

    async def execute(self, **params):
        # 即使同一批中较早的调用收紧了权限，也不能使用注册时的旧快照。
        if not self.registry.is_available(self.name):
            return '{"status":"cancelled"}'
        return self.registry.execute(self.name, json.dumps(params, ensure_ascii=False)).content


class LocalReply(Exception):
    """阻止本地终止后自动发起下一次模型请求。"""


class StopLocally(AgentHook):
    def __init__(self, tools):
        super().__init__()
        self.tools = tools

    async def after_iteration(self, context):
        if self.tools.local_reply is not None:
            raise LocalReply


async def no_compaction(messages, prefix):
    pytest.fail("短对话不应触发 nanobot 的二次压缩")


def runtime(request):
    return LLMRuntime.capture(ReplayProvider(request), "test", context_window_tokens=32768)


def run(spec):
    return asyncio.run(AgentRunner().run(spec))


def adapted_loop(messages, request, *, tools, guard=True):
    """实验只覆盖短对话、串行调用和本地终止。保留现有客户端的请求预算和校验。"""
    registry = ToolRegistry()
    for definition in tools.schemas():
        registry.register(CampusTool(tools, definition["function"]))
    spec = AgentRunSpec(
        initial_messages=messages,
        tools=registry,
        runtime=runtime(request),
        max_iterations=4,
        max_tool_result_chars=4096,
        concurrent_tools=False,
        consolidate_history=no_compaction,
        hook=StopLocally(tools) if guard else None,
    )
    try:
        result = run(spec)
    except LocalReply:
        assert tools.local_reply is not None
        return tools.local_reply
    assert not result.error and result.final_content
    return result.final_content


def test_direct_integration_boundaries(api):
    """依次补齐前一项要求，确认真实包阻塞在哪一步。"""
    tools = build_registry()

    def request(messages, tool_choice):
        return api.client._request(messages, tool_choice, tools)

    spec = AgentRunSpec(
        initial_messages=[{"role": "user", "content": "测试"}],
        tools=tools,
        runtime=request,
        max_iterations=4,
        max_tool_result_chars=4096,
    )
    with pytest.raises(ValueError, match="consolidate_history is required"):
        run(spec)
    spec.consolidate_history = no_compaction
    with pytest.raises(AttributeError, match="provider"):
        run(spec)
    spec.runtime = runtime(request)
    with pytest.raises(AttributeError, match="get_definitions"):
        run(spec)
    assert not api.requests


def test_without_guard_runner_continues_after_local_stop(api, monkeypatch, chat, memory, confirm):
    """同一请求只改变终止保护。两次界面都显示拒绝，实际请求次数不同。"""
    memory.board.save(TaskDraft(title="虚构的未授权任务"))
    confirm.side_effect = [False, False]
    for guard in (False, True):
        monkeypatch.setattr(api.client, "run_with_tools", partial(adapted_loop, guard=guard))
        responses = [{"tool_calls": [call("private", "list_tasks")]}]
        if not guard:
            responses.append({"content": "额外回答"})
        reply, requests = chat("帮我排一下待办的优先级", *responses)
        assert "未获授权" in reply and "虚构的未授权任务" not in str(requests)
        assert len(requests) == (1 if guard else 2)
        if not guard:
            assert results(requests[1])["private"]["status"] == "cancelled"
    assert confirm.call_count == 2


def test_duplicate_read_cost(api, monkeypatch, room_tools):
    """对同一只读工具重复请求，分别统计两种循环的真实执行次数。"""
    tools = room_tools
    execute = Mock(wraps=tools.execute)
    monkeypatch.setattr(tools, "execute", execute)
    args = {"building": 1, "room": 2}

    def request(messages, tool_choice):
        return api.client._request(messages, tool_choice, tools)

    for loop, expected in [(run_with_tools, 1), (adapted_loop, 2)]:
        execute.reset_mock()
        api.responses.extend(
            [
                {"tool_calls": [call("first", "room_capacity", **args)]},
                {"tool_calls": [call("repeat", "room_capacity", **args)]},
                {"content": "20 个座位"},
            ]
        )
        assert loop([{"role": "user", "content": "查教室"}], request, tools=tools) == "20 个座位"
        assert execute.call_count == expected
        paired = results(api.requests[-1])
        assert paired["first"]["seats"] == paired["repeat"]["seats"] == 20


class TestAdaptedRunner(_Scenarios):
    @pytest.fixture(autouse=True)
    def replace_loop(self, api, monkeypatch):
        runner = Mock(wraps=adapted_loop)
        monkeypatch.setattr(api.client, "run_with_tools", runner)
        yield
        assert runner.called, "回放必须经过 nanobot 适配层"
