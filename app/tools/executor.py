"""校验整批工具调用。按顺序执行，每次提问独立缓存。"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from app.tools.registry import ToolRegistry
from app.tools.result import ToolResult

logger = logging.getLogger("campus.trace")
MAX_CALLS_PER_ROUND = 4


class AgentLoopError(ValueError):
    """本轮无法继续。错误说明可以直接展示给用户。"""


class CallRejected(AgentLoopError):
    """整批调用均未执行，原因可交回模型改正。之前轮次的已提交操作仍有效。"""

    def __init__(self, message: str, feedback: str, call_ids: list[str]):
        super().__init__(message)
        self.feedback = feedback
        self.call_ids = call_ids

    @property
    def messages(self) -> list[dict]:
        """每个调用都要有配对的结果，否则下一次请求不符合接口协议。"""
        content = json.dumps(
            {"status": "rejected", "error": self.feedback},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return [
            {"role": "tool", "tool_call_id": call_id, "content": content}
            for call_id in self.call_ids
        ]


class UnknownToolError(CallRejected):
    """模型使用了不存在的工具名。"""


class FunctionRequest(BaseModel):
    name: str
    arguments: str


class ToolCall(BaseModel):
    id: str = Field(min_length=1)
    type: Literal["function"]
    function: FunctionRequest


def validate_calls(
    raw_calls: list, tools: ToolRegistry, scope: frozenset[str] | None = None
) -> list[ToolCall]:
    """先核对整批调用的格式、ID 和工具名，再执行其中的函数。

    格式或 ID 损坏时无法配对结果，只能停止。其余问题抛出 CallRejected，由调度器交回模型改正。
    """
    try:
        calls = [ToolCall.model_validate(raw) for raw in raw_calls]
    except ValidationError as exc:
        raise AgentLoopError("模型返回的工具调用格式无效") from exc

    if len({call.id for call in calls}) != len(calls):
        raise AgentLoopError("同一轮出现重复的工具调用 ID")
    ids = [call.id for call in calls]
    if any(call.function.name not in tools for call in calls):
        raise UnknownToolError(
            "模型请求了未注册的工具",
            "工具名不存在，本批调用均未执行。请从已提供的工具中选择，或直接回答。",
            ids,
        )
    if len(calls) > MAX_CALLS_PER_ROUND:
        raise CallRejected(
            f"单轮工具调用超过 {MAX_CALLS_PER_ROUND} 次",
            f"一次最多 {MAX_CALLS_PER_ROUND} 个调用，本批 {len(calls)} 个均未执行。请分批重新调用。",
            ids,
        )
    if scope is not None and any(call.function.name not in scope for call in calls):
        raise CallRejected(
            "补查超出本轮操作范围，已停止。",
            "本轮修订不能使用这个工具，本批调用均未执行。请改用仍然提供的工具，或直接回答。",
            ids,
        )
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


class ToolExecutor:
    def __init__(self, tools: ToolRegistry, checkpoint: Callable[[], None]):
        self.tools = tools
        self.checkpoint = checkpoint
        self._cache: dict[tuple[str, str], ToolResult] = {}
        # 只读缓存可失效，已受理的操作不可重放。二者生命周期不同。
        self._effects: dict[tuple[str, str], ToolResult] = {}

    def execute_batch(self, raw_calls: list) -> BatchResult:
        calls = validate_calls(raw_calls, self.tools)
        signature = tuple(_call_key(call.function) for call in calls)
        if len(calls) > 1:
            self.checkpoint()
            self.tools.preview_batch(signature)
        run = self.tools.run
        run.scheduled.extend(c.function.name for c in calls)
        messages = []
        cached_only = True
        for call, key in zip(calls, signature, strict=True):
            self.checkpoint()
            fn = call.function
            cached = None
            if self.tools.is_available(fn.name):
                cached = self._effects.get(key)
                if cached is None and self.tools.can_reuse(fn.name):
                    cached = self._cache.get(key)
            result = self.tools.dispatch(fn.name, fn.arguments, call_id=call.id, cached=cached)
            run.scheduled.pop(0)
            if cached is not None:
                logger.info("[Tool Cache] 复用本轮结果 %s", fn.name)
            else:
                cached_only = False
                if self.tools.changes_state(fn.name) and (
                    result.local_reply
                    or result.status in {"saved", "cancelled", "declined", "unverified"}
                ):
                    self._effects[key] = result
                if self.tools.can_reuse(fn.name) and result.status == "ok":
                    self._cache[key] = result
                elif self.tools.changes_state(fn.name):
                    self._cache.clear()
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result.content})
        return BatchResult(messages, signature, cached_only)
