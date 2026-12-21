import json

import pytest

from pydantic import BaseModel, ValidationError

from app.tool_registry import Tool, ToolRegistry
from app.tool_calling import registry, run_with_tools

def test_new_tool():

    class Args(BaseModel):
        hours: int

    def to_minutes(args):
        return {"minutes": args.hours * 60}

    local = ToolRegistry()

    tool = Tool(
        name="to_minutes",
        description="将小时转换为分钟",
        args_model=Args,
        handler=to_minutes
    )

    local.register(tool)

    assert local.schemas()[0]["function"]["name"] == "to_minutes"

    result = local.execute(
        "to_minutes",
        '{"hours": 2}'
    )

    assert json.loads(result) == {
        "minutes": 120
    }

    with pytest.raises(ValueError, match="已注册"):
        local.register(tool)