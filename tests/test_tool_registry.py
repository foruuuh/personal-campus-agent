import json
import logging

import pytest
from app.tool_registry import Tool, ToolRegistry
from app.tool_result import ToolResult
from pydantic import BaseModel


def test_new_tool():
    class Args(BaseModel):
        hours: int

    def to_minutes(args):
        return {"minutes": args.hours * 60}

    local = ToolRegistry()

    tool = Tool(
        name="to_minutes", description="将小时转换为分钟", args_model=Args, handler=to_minutes
    )

    local.register(tool)

    assert local.schemas()[0]["function"]["name"] == "to_minutes"

    result = local.execute("to_minutes", '{"hours": 2}')
    assert isinstance(result, ToolResult)
    assert result.status == "ok" and not result.terminate
    assert json.loads(result.content) == {"minutes": 120}

    with pytest.raises(ValueError, match="已注册"):
        local.register(tool)


def test_new_tool_trace_only_shows_name(caplog):
    class Args(BaseModel):
        note: str

    local = ToolRegistry()
    local.register(Tool("read_note", "读取笔记", Args, lambda args: {"text": args.note}))
    caplog.set_level(logging.INFO, logger="campus.trace")
    result = local.execute("read_note", '{"note":"私人笔记"}').content
    assert json.loads(result) == {"text": "私人笔记"}
    assert caplog.messages == ["\n[Tool Call] read_note"]
