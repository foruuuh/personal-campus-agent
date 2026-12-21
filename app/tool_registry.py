import json

from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable

class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:

        if tool.name in self._tools:
            raise ValueError(f"工具已注册：{tool.name}")

        self._tools[tool.name] = tool



    def schemas(self) -> list[dict]:
        result = []

        for tool in self._tools.values():
            result.append({
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.args_model.model_json_schema(),
                },
            })

        return result

    def schemas(self) -> list[dict]:
        result = []

        for tool in self._tools.values():
            result.append({
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.args_model.model_json_schema(),
                },
            })

        return result

    

    def execute(self, name: str, arguments: str) -> str:

        tool = self._tools.get(name)

        if tool is None:
            raise ValueError(f"未注册的工具：{name}")

        try:
            args = tool.args_model.model_validate_json(
                arguments
            )

        except ValidationError:
            return json.dumps(
                {"error": "工具参数无效，请核对参数。"},
                ensure_ascii=False
            )

        result = tool.handler(args)

        return json.dumps(result, ensure_ascii=False)