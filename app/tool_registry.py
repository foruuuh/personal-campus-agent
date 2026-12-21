import json
import logging
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

logger = logging.getLogger("campus.trace")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable
    # 涉及个人信息的工具默认只展示名称。
    trace_details: bool = False


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}
        self._hide_details = False

    def hide_details(self) -> None:
        """当前工具集后续仅记录工具名，避免输出从个人资料推导的参数。"""
        self._hide_details = True

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具已注册：{tool.name}")

        self._tools[tool.name] = tool

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def schemas(self) -> list[dict]:
        result = []

        for tool in self._tools.values():
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.args_model.model_json_schema(),
                    },
                }
            )

        return result

    def execute(self, name: str, arguments: str) -> str:
        tool = self._tools.get(name)

        if tool is None:
            raise ValueError(f"未注册的工具：{name}")

        logger.info("\n[Tool Call] %s", name)
        show_details = (
            tool.trace_details and not self._hide_details and logger.isEnabledFor(logging.INFO)
        )
        try:
            args = tool.args_model.model_validate_json(arguments)
        except ValidationError:
            logger.info("[Arguments] 参数校验失败，已跳过执行")
            result = {"error": "工具参数无效，请核对参数。"}
        else:
            if show_details:
                logger.info("[Arguments] %s", args.model_dump_json())
            result = tool.handler(args)

        output = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        if show_details:
            logger.info("[Tool Result] %s", output)
        return output
