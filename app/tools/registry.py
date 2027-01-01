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


def slim_schema(node, *, keep_null: bool = False):
    """去掉对选参没有帮助的自动标题、空值分支和空默认值。只影响声明，参数仍按原模型校验。"""
    if isinstance(node, list):
        return [slim_schema(item, keep_null=keep_null) for item in node]
    if not isinstance(node, dict):
        return node
    result = {}
    for key, value in node.items():
        if key == "title":
            continue
        if key in ("properties", "$defs"):
            # 这一层的键是业务字段名或类型名，名为 title 的字段必须保留。
            result[key] = {k: slim_schema(v, keep_null=keep_null) for k, v in value.items()}
        elif key in ("enum", "const", "default", "required"):
            result[key] = value
        else:
            result[key] = slim_schema(value, keep_null=keep_null)
    if keep_null:
        return result
    if "anyOf" in result:
        branches = [b for b in result["anyOf"] if b != {"type": "null"}]
        if len(branches) == 1:
            del result["anyOf"]
            result = {**branches[0], **result}
        else:
            result["anyOf"] = branches
    if "default" in result and result["default"] is None:
        del result["default"]
    return result


def argument_problems(exc: ValidationError) -> list[dict[str, str]]:
    """告诉模型哪个字段为什么不合格。不回传它填写的原值，避免个人资料再次进入上下文。"""
    problems = []
    for error in exc.errors(include_input=False, include_url=False, include_context=False)[:5]:
        field = ".".join(str(part) for part in error["loc"]) or "arguments"
        problems.append({"field": field, "reason": error["msg"].removeprefix("Value error, ")})
    return problems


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
    # 显式传 null 有“清空原条件”的含义时，声明中保留空值分支。
    nullable: bool = False
    # 外部服务自带参数声明时原样使用，不从 args_model 生成。
    parameters: dict | None = None
    # 工具可能在一轮中途被用户关闭。声明和缓存均须遵守当前授权。
    available: Callable[[], bool] | None = None
    # 仅允许主动检查取消信号且没有写入行为的工具使用。
    can_stop: bool = False

    def schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters
                if self.parameters is not None
                else slim_schema(self.args_model.model_json_schema(), keep_null=self.nullable),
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

    def names(self, *, keep: str) -> frozenset[str]:
        """可用的只读工具，加上指定的一个变更工具。"""
        return frozenset(
            t.name
            for t in self._tools.values()
            if self.is_available(t.name) and (not t.changes_state or t.name == keep)
        )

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
        tool = self._tools.get(name)
        return (
            tool is not None
            and self.permissions.visible(name)
            and (tool.available is None or bool(tool.available()))
        )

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
        tool = self._tools.get(name)
        if cached is not None and tool and tool.available and not tool.available():
            cached = None
        # 模型可在两次请求中复用 call_id，业务操作编号始终由本机分配。
        self.operation_id = (
            uuid4().hex if call_id and self.changes_state(name) and cached is None else ""
        )
        info = dict(
            tool=name, call_id=call_id, cached=cached is not None, operation_id=self.operation_id
        )
        can_stop = bool(tool and tool.can_stop and not tool.changes_state and not self.run.change_attempted)
        self.emit(Kind.TOOL_STARTED, **info, can_stop=can_stop)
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
        if tool.available and not tool.available():
            return ToolResult.from_payload(
                {"status": "unavailable", "reason": "工具已关闭或连接已变更，未发出请求"}
            )
        if tool.changes_state:
            self.run.change_attempted = True

        try:
            args = tool.args_model.model_validate_json(arguments)
        except ValidationError as exc:
            logger.info("[Arguments] 参数校验失败，已跳过执行")
            return ToolResult.from_payload(
                {
                    "error": "工具参数无效，未执行。请按 problems 修正后重新调用。",
                    "problems": argument_problems(exc),
                }
            )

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
