import logging
from collections.abc import Callable
from dataclasses import dataclass
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from app.runtime.events import Kind
from app.runtime.output import OutputPolicy
from app.runtime.permissions import Decision, PermissionManager
from app.runtime.state import RunState
from app.tools.result import Execution, ToolResult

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
    def __init__(
        self, permissions: PermissionManager | None = None, *, run: RunState | None = None
    ):
        self._tools: dict[str, Tool] = {}
        self.on_event: Callable | None = None
        self.permissions = permissions or PermissionManager()
        self._hide_details = False
        self._call_id = ""
        self.run = run or RunState()
        self.operation_id = ""
        self.output = OutputPolicy()

    @property
    def executions(self):
        return self.run.executions

    @property
    def evidence(self):
        return self.run.evidence

    def changes_state(self, name: str) -> bool:
        return self._tools[name].changes_state

    @property
    def local_reply(self) -> str | None:
        return self.run.render() or None

    def hide_details(self) -> None:
        """当前工具集后续仅记录工具名，避免输出从个人资料推导的参数。"""
        self._hide_details = True

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具已注册：{tool.name}")
        self._tools[tool.name] = tool
        if self.run.read_only and tool.changes_state:
            self.disable(tool.name)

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
        return name in self._tools and self.permissions.visible(name)

    def schemas(self) -> list[dict]:
        return [tool.schema() for tool in self._tools.values() if self.is_available(tool.name)]

    def emit(self, kind: Kind, **data):
        if self.on_event:
            if kind in (Kind.THINKING, Kind.REVIEW):
                # 只在等待模型且之前没有写操作时提供停止入口，不能用停止来撤回提交。
                data["can_stop"] = all(
                    e.name in self._tools
                    and not e.result.committed
                    and not self._tools[e.name].changes_state
                    for e in self.executions
                )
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
        # 模型可在两次请求中复用 call_id，业务操作编号始终由本机分配。
        self.operation_id = (
            uuid4().hex if call_id and self.changes_state(name) and cached is None else ""
        )
        info = dict(
            tool=name, call_id=call_id, cached=cached is not None, operation_id=self.operation_id
        )
        self.emit(Kind.TOOL_STARTED, **info)
        status = "error"
        try:
            result = cached if cached is not None else self._execute(name, arguments)
            op = result.operation_id or self.operation_id
            if not op and result.local_reply and cached is None:
                op = self.run.run_id if not call_id else uuid4().hex
            info["operation_id"] = op
            self.executions.append(Execution(call_id, name, result, cached is not None, op))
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
            self.operation_id = ""
            self.emit(Kind.TOOL_FINISHED, status=status, **info)

    @property
    def receipt(self) -> str | None:
        return "\n\n".join(r.text for r in self.run.receipts if r.committed) or None

    def _execute(self, name: str, arguments: str) -> ToolResult:
        """执行前重新检查权限。同批较早的调用可能已经收窄工具范围。"""
        tool = self._tools.get(name)
        if tool is None:
            raise ValueError(f"未注册的工具：{name}")

        logger.info("\n[Tool Call] %s", name)
        if not self.permissions.current():
            return ToolResult.from_payload({"status": "cancelled"})
        if blocked := self.permissions.blocked(name):
            return ToolResult.from_payload({"status": blocked})
        if tool.changes_state:
            self.run.change_attempted = True

        try:
            args = tool.args_model.model_validate_json(arguments)
        except ValidationError:
            logger.info("[Arguments] 参数校验失败，已跳过执行")
            return ToolResult.from_payload({"error": "工具参数无效，请核对参数。"})

        raw = tool.handler(args)
        result = raw if isinstance(raw, ToolResult) else ToolResult.from_payload(raw)
        if (
            not result.local_reply
            and tool.trace_details
            and not self._hide_details
            and logger.isEnabledFor(logging.INFO)
        ):
            logger.info("[Arguments] %s", args.model_dump_json())
            logger.info("[Tool Result] %s", result.content)
        return result
