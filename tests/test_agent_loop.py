"""运行时边界。使用可控时钟、模拟请求和真实注册表。"""

from unittest.mock import Mock

import pytest
from app.agent import SYSTEM_PROMPT
from app.agent_loop import AgentLoop
from app.permissions import PermissionManager
from app.tool_executor import AgentLoopError
from app.tool_registry import Tool, ToolRegistry
from pydantic import BaseModel


def call(key):
    return {"id": str(key), "type": "function", "function": {"name": "probe", "arguments": "{}"}}


def loop(request, handler, permissions=None, **options):
    class Empty(BaseModel):
        pass

    tools = ToolRegistry(permissions)
    tools.register(Tool("probe", "测试", Empty, handler))
    return AgentLoop(request, tools, **options)


def test_changing_results_allow_eight_rounds_and_then_final_answer():
    choices = []

    def request(messages, tool_choice):
        choices.append(tool_choice)
        if tool_choice == "none":
            assert len(messages) == 16
            return {"content": "完成"}
        return {"tool_calls": [call(len(choices))]}

    runner = loop(request, lambda args: {"progress": len(choices)})
    assert runner.run([]) == "完成"
    assert choices == ["auto"] * 8 + ["none"]


def test_repeated_non_reusable_result_stops_before_third_execution():
    handler = Mock(return_value={"status": "empty"})
    request = Mock(
        side_effect=[{"tool_calls": [call(1)]}, {"tool_calls": [call(2)]}, {"content": "没有结果"}]
    )
    assert loop(request, handler).run([]) == "没有结果"
    assert handler.call_count == 2 and request.call_args.kwargs["tool_choice"] == "none"


def test_timeout_checks_after_model_and_before_tool(monkeypatch):
    clock = [0]
    monkeypatch.setattr("app.agent_loop.monotonic", lambda: clock[0])

    def request(messages, tool_choice):
        clock[0] += 11
        return {"tool_calls": [call(1)]}

    with pytest.raises(AgentLoopError, match="超时"):
        loop(request, pytest.fail, timeout=10).run([])


@pytest.mark.parametrize("cancel", [False, True])
def test_interruption_or_permission_change_between_two_tools(cancel):
    calls = []

    def check_cancelled():
        if calls and cancel:
            raise InterruptedError

    permissions = PermissionManager(current=lambda: not calls, check_cancelled=check_cancelled)

    def handler(args):
        calls.append(1)
        return {"status": "ok"}

    request = Mock(return_value={"tool_calls": [call(1), call(2)]})
    with pytest.raises(InterruptedError if cancel else AgentLoopError):
        loop(request, handler, permissions).run([])
    assert calls == [1] and request.call_count == 1


def test_only_exact_read_grants_reusable_until_denial_or_scope_change():
    confirm = Mock(side_effect=[True, True, True, False, True])
    valid = [True]
    manager = PermissionManager(confirm, current=lambda: valid[0])
    for _ in range(2):
        assert manager.approve("notice", "正文", reuse=True)
        assert manager.approve("tasks.write", "变更", reuse=True)
    assert not manager.approve("notice", "更新后正文", reuse=True)
    assert not manager.approve("notice", "正文", reuse=True)
    assert manager.approve("tasks", "正文", reuse=True)
    valid[0] = False
    assert not manager.approve("tasks", "正文", reuse=True)
    assert confirm.call_count == 5


def test_system_prompt_does_not_force_domain_specific_tools():
    assert len(SYSTEM_PROMPT) < 300
    for name in ("get_study_preferences", "search_szu_notices", "list_tasks"):
        assert name not in SYSTEM_PROMPT


def test_retry_rechecks_permission_before_resending_private_context(api, monkeypatch):
    import httpx2 as httpx
    from app.llm import retry

    current = Mock(side_effect=[True, False])
    tools = ToolRegistry(PermissionManager(current=current))
    monkeypatch.setattr(retry.time, "sleep", lambda _: None)
    api.responses.append(httpx.Response(503))
    # 第一个请求在发出时已授权。等待重试时用户撤销授权。
    with pytest.raises(AgentLoopError, match="授权"):
        api.client._request([{"role": "user", "content": "测试"}], "none", tools)
    assert len(api.requests) == 1
