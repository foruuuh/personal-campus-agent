import json
import logging
from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.tool_registry import Tool, ToolRegistry

logger = logging.getLogger("campus.trace")
MAX_CALLS_PER_ROUND = 4


class AgentLoopError(ValueError):
    """本轮无法继续。错误说明可以直接展示给用户。"""


class UnknownToolError(AgentLoopError):
    """整批调用被拒绝，之前轮次的已提交操作仍有效。"""


class StudyArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    sessions: int = Field(ge=1)
    focus_minutes: int = Field(ge=1)
    break_minutes: int = Field(ge=0)


def study_time(args: StudyArgs) -> dict[str, int]:
    study = args.sessions * args.focus_minutes

    rest = (args.sessions - 1) * args.break_minutes

    return {
        "study": study,
        "rest": rest,
        "total": study + rest,
    }


class FunctionRequest(BaseModel):
    name: str
    arguments: str


class ToolCall(BaseModel):
    id: str = Field(min_length=1)
    type: Literal["function"]
    function: FunctionRequest


def build_registry() -> ToolRegistry:
    tools = ToolRegistry()
    tools.register(
        Tool(
            name="study_time",
            description=(
                "计算学习、休息和总耗时，单位为分钟。"
                "需要学习段数、每段学习分钟数、段间休息分钟数。"
                "最后一段后不休息。已有对应日期的专注和休息时长时直接计算。"
            ),
            args_model=StudyArgs,
            handler=study_time,
            trace_details=True,
            reusable=True,
        )
    )
    return tools


registry = build_registry()


def _validate_calls(raw_calls: list, tools: ToolRegistry) -> list[ToolCall]:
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


def run_with_tools(
    messages: list[dict],
    request: Callable,
    *,
    max_tool_rounds: int = 3,
    tools: ToolRegistry = registry,
) -> str:
    """一次用户提问可执行多轮工具。用完额度后，留一次请求生成最终回复。"""
    if max_tool_rounds < 0:
        raise ValueError("工具轮数不能为负数")
    if tools.local_reply is not None:
        return tools.local_reply

    context = list(messages)
    results: dict[tuple[str, str], str] = {}
    duplicates_only = False
    for step in range(max_tool_rounds + 1):
        last = step == max_tool_rounds or duplicates_only or not tools.has_available_tools
        mode = "none" if last else "auto"
        logger.info("\n[Agent Loop] 第 %d 次模型请求", step + 1)
        reply = request(context, tool_choice=mode)
        raw_calls = reply.get("tool_calls")

        if raw_calls is None or raw_calls == []:
            text = reply.get("content")
            if not isinstance(text, str) or not text.strip():
                raise AgentLoopError("模型未返回最终文本")
            return text.strip()

        if last:
            if step == max_tool_rounds:
                raise AgentLoopError("已到工具轮数上限，模型仍要求调用工具")
            raise AgentLoopError("已要求直接回答，模型仍要求调用工具")
        if not isinstance(raw_calls, list):
            raise AgentLoopError("模型返回的工具调用列表无效")
        calls = _validate_calls(raw_calls, tools)

        # 保留模型的原始请求，每个结果通过 ID 和这条请求中的调用配对。
        context = [*context, reply]
        duplicates_only = True
        for call in calls:
            fn = call.function
            key = _call_key(fn)
            if tools.can_reuse(fn.name) and key in results:
                logger.info("[Tool Cache] 复用本轮结果 %s", fn.name)
                result = results[key]
            else:
                duplicates_only = False
                result = tools.execute(fn.name, fn.arguments)
                # 关闭自动检索时，用户可能在模型发起的查询中取消授权。
                if tools.local_reply is not None:
                    return tools.local_reply
                if tools.can_reuse(fn.name):
                    results[key] = result
                else:
                    # 写入会改变查询结果，取消授权后也不能再复用之前的读取。
                    results.clear()
            context.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": result,
                }
            )

    raise AgentLoopError("本轮未得到最终回复")
