import logging
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from app.events import Kind
from app.permissions import Decision, PermissionManager
from app.tool_result import Execution, Revision, ToolResult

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
    # 用途声明只用于识别和当前目标冲突的提议，不代替工具的实际授权。
    changes_state: bool = False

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
        self.on_event: Callable | None = None
        self.permissions = permissions or PermissionManager()
        self._hide_details = False
        self._terminal: ToolResult | None = None
        self._call_id = ""
        self.executions: list[Execution] = []
        # 审阅器只返回纠正建议，不持有工具权限。
        self.hold_preview: Callable[[], bool] = lambda: False
        self.check_draft: Callable[[str], Revision | None] | None = None
        self.check_proposal: Callable[[Tool, BaseModel], ToolResult | None] | None = None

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

    @property
    def has_change_tools(self) -> bool:
        return any(t.changes_state and self.is_available(t.name) for t in self._tools.values())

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

    def emit(self, kind: Kind, **data):
        if self.on_event:
            self.on_event(kind, **data)

    def dispatch(
        self, name: str, arguments: str, *, call_id: str = "", cached: ToolResult | None = None
    ) -> ToolResult:
        if cached is not None:
            return self._record(name, arguments, call_id, cached)
        previous, self._call_id = self._call_id, call_id
        try:
            return self.execute(name, arguments)
        finally:
            self._call_id = previous

    def execute(self, name: str, arguments: str) -> ToolResult:
        return self._record(name, arguments, self._call_id)

    def _record(self, name, arguments, call_id, cached=None):
        """直接执行和模型调度共用事件与回执，不向客户端复制敏感参数。"""
        info = dict(tool=name, call_id=call_id, cached=cached is not None)
        self.emit(Kind.TOOL_STARTED, **info)
        status = "error"
        try:
            result = cached if cached is not None else self._execute(name, arguments)
            self.executions.append(Execution(call_id, name, result, cached is not None))
            status = result.status
            if result.preview is not None:
                info["preview"] = result.preview
            if result.item_count is not None:
                info["item_count"] = result.item_count
            return result
        except InterruptedError:
            status = "cancelled"
            raise
        finally:
            self.emit(Kind.TOOL_FINISHED, status=status, **info)

    @property
    def receipt(self) -> str | None:
        return next(
            (e.result.local_reply for e in reversed(self.executions) if e.result.committed), None
        )

    def _execute(self, name: str, arguments: str) -> ToolResult:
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

        if tool.changes_state and self.check_proposal:
            conflict = self.check_proposal(tool, args)
            if not self.permissions.current():
                return ToolResult.from_payload({"status": "cancelled"})
            if conflict is not None:
                return conflict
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
