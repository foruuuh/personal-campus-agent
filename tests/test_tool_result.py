"""工具结果的公开内容、本地数据、权限与同轮缓存边界。"""

import json
import logging
from unittest.mock import Mock

import pytest
from app.tool_calling import run_with_tools
from app.tool_registry import Tool, ToolRegistry
from app.tool_result import ToolResult
from pydantic import BaseModel


class Query(BaseModel):
    keyword: str = ""


def batch(*names):
    return {
        "role": "assistant",
        "tool_calls": [
            {"id": str(i), "type": "function", "function": {"name": name, "arguments": "{}"}}
            for i, name in enumerate(names)
        ],
    }


def test_public_content_is_a_snapshot_and_only_it_reaches_model_and_cache(caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    payload = {"count": 1}
    result = ToolResult.from_payload(payload, details={"body": "内部正文", "ref": object()})
    payload["body"] = "事后追加"
    assert result.status == "ok" and not result.is_error and not result.terminate
    assert result.details["body"] == "内部正文"
    tools = ToolRegistry()
    handler = Mock(return_value=result)
    tools.register(Tool("search", "查找", Query, handler, trace_details=True, reusable=True))
    request = Mock(side_effect=[batch("search", "search"), {"content": "找到一条"}])
    assert run_with_tools([], request, tools=tools) == "找到一条"
    handler.assert_called_once()
    first, second = request.call_args.args[0][-2:]
    assert first == {"role": "tool", "tool_call_id": "0", "content": '{"count":1}'}
    assert second == {**first, "tool_call_id": "1"}
    for private in ("内部正文", "事后追加"):
        assert private not in caplog.text + repr(result) + repr(request.call_args_list)


def test_local_result_stops_batch_and_cannot_be_replayed(caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    result = ToolResult.local("本机回执", status="saved", details={"id": "内部标识"})
    tools = ToolRegistry()
    tools.register(Tool("save", "保存", Query, lambda _: result, trace_details=True))
    tools.register(Tool("other", "其他", Query, pytest.fail))
    request = Mock(return_value=batch("save", "other"))
    assert run_with_tools([], request, tools=tools) == "本机回执"
    request.assert_called_once()
    assert tools.local_reply == result.local_reply and result.terminate
    assert json.loads(result.content) == {"status": "saved"}
    assert not tools.has_available_tools and not tools.schemas()
    assert tools.execute("other", "{}").status == "cancelled"
    assert "本机回执" not in caplog.text + repr(result)
    assert "内部标识" not in caplog.text + repr(result)
    with pytest.raises(ValueError):
        ToolResult.local(" ")


def test_invalid_input_never_echoes_private_arguments(caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    tools = ToolRegistry()
    tools.register(Tool("search", "查询", Query, pytest.fail, trace_details=True))
    result = tools.execute("search", '{"keyword":["保密内容"]}')
    assert result.is_error and not result.terminate
    assert "error" in json.loads(result.content)
    assert "保密内容" not in result.content + caplog.text
    with pytest.raises(ValueError, match="未注册"):
        tools.execute("missing", "{}")


def test_recoverable_error_is_not_cached_and_does_not_terminate():
    tools = ToolRegistry()
    handler = Mock(side_effect=[{"error": "暂时不可用"}, {"count": 2}])
    tools.register(Tool("search", "查询", Query, handler, reusable=True))
    request = Mock(side_effect=[batch("search"), batch("search"), {"content": "已恢复"}])
    assert run_with_tools([], request, tools=tools) == "已恢复"
    assert handler.call_count == 2
    first, second = [m for m in request.call_args.args[0] if m["role"] == "tool"]
    assert "error" in json.loads(first["content"])
    assert json.loads(second["content"]) == {"count": 2}


def test_same_batch_cannot_reuse_data_or_call_tool_after_revocation():
    tools = ToolRegistry()
    read = Mock(return_value={"count": 2})

    def revoke(_):
        tools.restrict_to()
        return {"status": "cancelled"}

    tools.register(Tool("read", "读取", Query, read, reusable=True))
    tools.register(Tool("revoke", "撤销", Query, revoke))
    request = Mock(side_effect=[batch("read", "revoke", "read"), {"content": "已停止"}])
    run_with_tools([], request, tools=tools)
    read.assert_called_once()
    assert json.loads(request.call_args.args[0][-1]["content"]) == {"status": "cancelled"}
    tools.register(Tool("late", "稍后注册", Query, pytest.fail))
    tools.restrict_to("late")
    assert tools.execute("late", "{}").status == "cancelled"
    assert not tools.schemas()


def test_omitting_schema_preserves_local_checks_but_disabling_prevents_execution():
    tools = ToolRegistry()
    verify = Mock(return_value={"status": "ok"})
    tools.register(Tool("verify", "本机核对", Query, verify, reusable=True))
    tools.omit_from_prompt("verify")
    assert tools.schemas() == [] and not tools.can_reuse("verify")
    assert tools.execute("verify", "{}").status == "ok"
    tools.disable("verify")
    assert tools.execute("verify", "{}").status == "skipped"
    verify.assert_called_once()


def test_handler_can_redact_trace_during_execution(caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    tools = ToolRegistry()

    def read(args):
        tools.hide_details()
        return {"text": args.keyword}

    tools.register(Tool("read", "读取", Query, read, trace_details=True))
    result = tools.execute("read", '{"keyword":"私有信息"}')
    assert json.loads(result.content) == {"text": "私有信息"}
    assert caplog.messages == ["\n[Tool Call] read"]
