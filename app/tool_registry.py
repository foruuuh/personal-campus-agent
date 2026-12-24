import logging
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from app.permissions import Decision, PermissionManager
from app.tool_result import ToolResult

logger = logging.getLogger("campus.trace")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[..., ToolResult | dict]
    # 涉及个人信息的工具默认只展示名称。
    trace_details: bool = False
    # 仅允许明确声明的只读工具在一次提问中复用结果。
    reusable: bool = False
    preview_batch: Callable | None = None

    def schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_model.model_json_schema(),
            },
        }


class ToolRegistry:
    def __init__(self, permissions: PermissionManager | None = None):
        self._tools: dict[str, Tool] = {}
        self.permissions = permissions or PermissionManager()
        self._hide_details = False
        self._terminal: ToolResult | None = None

    @property
    def local_reply(self) -> str | None:
        return self._terminal.local_reply if self._terminal is not None else None

    def finish_locally(self, reply: str, *, status: str = "cancelled") -> None:
        """记忆预检可能在模型调用前直接结束本轮。工具处理函数可直接返回 ToolResult.local。"""
        self._terminal = ToolResult.local(reply, status=status)

    def hide_details(self) -> None:
        """当前工具集后续仅记录工具名，避免输出从个人资料推导的参数。"""
        self._hide_details = True

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具已注册：{tool.name}")
        self._tools[tool.name] = tool

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def restrict_to(self, *names: str, status: Decision = "cancelled") -> None:
        self.permissions.restrict_to(*names, status=status)

    def disable(self, *names: str) -> None:
        self.permissions.disable(*names)

    def omit_from_prompt(self, *names: str) -> None:
        self.permissions.omit_from_prompt(*names)

    @property
    def has_available_tools(self) -> bool:
        return any(self.is_available(name) for name in self._tools)

    def can_reuse(self, name: str) -> bool:
        return self.is_available(name) and self._tools[name].reusable

    def preview_batch(self, calls):
        """只有同一只读工具的一组有效参数才可以合并授权。"""
        if len(calls) < 2 or len({name for name, _ in calls}) != 1:
            return
        name = calls[0][0]
        tool = self._tools[name]
        if not tool.preview_batch or not self.can_reuse(name):
            return
        try:
            args = [tool.args_model.model_validate_json(raw) for _, raw in calls]
        except ValidationError:
            return
        tool.preview_batch(args)

    def is_available(self, name: str) -> bool:
        return name in self._tools and self._terminal is None and self.permissions.visible(name)

    def schemas(self) -> list[dict]:
        return [tool.schema() for tool in self._tools.values() if self.is_available(tool.name)]

    def execute(self, name: str, arguments: str) -> ToolResult:
        """执行前重新检查权限。同批较早的调用可能已经收窄工具范围。"""
        tool = self._tools.get(name)
        if tool is None:
            raise ValueError(f"未注册的工具：{name}")

        logger.info("\n[Tool Call] %s", name)
        if not self.permissions.current() or self._terminal is not None:
            return ToolResult.from_payload({"status": "cancelled"})
        if blocked := self.permissions.blocked(name):
            return ToolResult.from_payload({"status": blocked})

        try:
            args = tool.args_model.model_validate_json(arguments)
        except ValidationError:
            logger.info("[Arguments] 参数校验失败，已跳过执行")
            return ToolResult.from_payload({"error": "工具参数无效，请核对参数。"})

        raw = tool.handler(args)
        if self._terminal is not None:
            # 字段授权检查也可能在执行过程中终止本轮。只保留本地回执。
            return self._terminal
        result = raw if isinstance(raw, ToolResult) else ToolResult.from_payload(raw)
        if result.terminate:
            self._terminal = result
        elif tool.trace_details and not self._hide_details and logger.isEnabledFor(logging.INFO):
            logger.info("[Arguments] %s", args.model_dump_json())
            logger.info("[Tool Result] %s", result.content)
        return result
