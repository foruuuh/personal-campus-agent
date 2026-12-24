"""校验整批工具调用。按顺序执行，每次提问独立缓存。"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from app.tool_registry import ToolRegistry
from app.tool_result import ToolResult

logger = logging.getLogger("campus.trace")
MAX_CALLS_PER_ROUND = 4


class AgentLoopError(ValueError):
    """本轮无法继续。错误说明可以直接展示给用户。"""


class UnknownToolError(AgentLoopError):
    """整批调用被拒绝，之前轮次的已提交操作仍有效。"""


class FunctionRequest(BaseModel):
    name: str
    arguments: str


class ToolCall(BaseModel):
    id: str = Field(min_length=1)
    type: Literal["function"]
    function: FunctionRequest


def validate_calls(raw_calls: list, tools: ToolRegistry) -> list[ToolCall]:
    """先核对整批调用的格式、ID 和工具名，再执行其中的函数。"""
    if len(raw_calls) > MAX_CALLS_PER_ROUND:
        raise AgentLoopError(f"单轮工具调用超过 {MAX_CALLS_PER_ROUND} 次")

    try:
        calls = [ToolCall.model_validate(raw) for raw in raw_calls]
    except ValidationError as exc:
        raise AgentLoopError("模型返回的工具调用格式无效") from exc

    if len({call.id for call in calls}) != len(calls):
        raise AgentLoopError("同一轮出现重复的工具调用 ID")
    if any(call.function.name not in tools for call in calls):
        raise UnknownToolError("模型请求了未注册的工具")
    return calls


def _call_key(fn: FunctionRequest) -> tuple[str, str]:
    """忽略 JSON 对象的键顺序和空白。调用 ID 只负责配对，不影响计算结果。"""
    try:
        arguments = json.dumps(json.loads(fn.arguments), sort_keys=True)
    except (ValueError, RecursionError):
        # 非法 JSON 仍交给工具原有的参数校验，允许模型改正。
        arguments = fn.arguments
    return fn.name, arguments


@dataclass(frozen=True)
class BatchResult:
    messages: list[dict]
    signature: tuple[tuple[str, str], ...]
    cached_only: bool
    local_reply: str | None = None


class ToolExecutor:
    def __init__(self, tools: ToolRegistry, checkpoint: Callable[[], None]):
        self.tools = tools
        self.checkpoint = checkpoint
        self._cache: dict[tuple[str, str], ToolResult] = {}

    def execute_batch(self, raw_calls: list) -> BatchResult:
        calls = validate_calls(raw_calls, self.tools)
        signature = tuple(_call_key(call.function) for call in calls)
        if len(calls) > 1:
            self.checkpoint()
            self.tools.preview_batch(signature)
        messages = []
        cached_only = True
        for call, key in zip(calls, signature, strict=True):
            self.checkpoint()
            fn = call.function
            cached = self._cache.get(key) if self.tools.can_reuse(fn.name) else None
            result = self.tools.dispatch(fn.name, fn.arguments, call_id=call.id, cached=cached)
            if cached is not None:
                logger.info("[Tool Cache] 复用本轮结果 %s", fn.name)
            else:
                cached_only = False
                if result.terminate:
                    # 不再发模型请求，避免建立不完整的请求/结果对。
                    return BatchResult([], signature, False, result.local_reply)
                if self.tools.can_reuse(fn.name) and result.status == "ok":
                    self._cache[key] = result
                else:
                    self._cache.clear()
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result.content})
        return BatchResult(messages, signature, cached_only)
