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
    # 仅允许明确声明的只读工具在一次提问中复用结果。
    reusable: bool = False


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}
        self._hidden: set[str] = set()
        self._hide_details = False
        self.local_reply: str | None = None

    def finish_locally(self, reply: str) -> None:
        """本轮已有确定的回复，无需继续执行工具或请求模型。"""
        self.restrict_to()
        self.local_reply = reply

    def hide_details(self) -> None:
        """当前工具集后续仅记录工具名，避免输出从个人资料推导的参数。"""
        self._hide_details = True

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具已注册：{tool.name}")

        self._tools[tool.name] = tool

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def restrict_to(self, *names: str) -> None:
        """只收窄本轮发给模型的工具列表。已发出的调用仍由处理函数检查授权。"""
        self._hidden.update(self._tools.keys() - set(names))

    def hide_from_model(self, name: str) -> None:
        self._hidden.add(name)

    @property
    def has_available_tools(self) -> bool:
        return bool(self._tools.keys() - self._hidden)

    def can_reuse(self, name: str) -> bool:
        return name not in self._hidden and self._tools[name].reusable

    def is_available(self, name: str) -> bool:
        return name in self._tools and name not in self._hidden and self.local_reply is None

    def schemas(self) -> list[dict]:
        result = []

        for tool in self._tools.values():
            if tool.name in self._hidden:
                continue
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
