import logging
from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.tool_registry import Tool, ToolRegistry

logger = logging.getLogger("campus.trace")
MAX_CALLS_PER_ROUND = 4


class AgentLoopError(ValueError):
    """本轮无法继续。错误说明可以直接展示给用户。"""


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
                "最后一段后不休息。按个人习惯计算时先查询对应日期的偏好。"
            ),
            args_model=StudyArgs,
            handler=study_time,
            trace_details=True,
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
        raise AgentLoopError("模型请求了未注册的工具")
    return calls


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

    context = list(messages)
    for step in range(max_tool_rounds + 1):
        last = step == max_tool_rounds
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
            break
        if not isinstance(raw_calls, list):
            raise AgentLoopError("模型返回的工具调用列表无效")
        calls = _validate_calls(raw_calls, tools)

        # 保留模型的原始请求，每个结果通过 ID 和这条请求中的调用配对。
        context = [*context, reply]
        for call in calls:
            fn = call.function
            result = tools.execute(fn.name, fn.arguments)
            context.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": result,
                }
            )

    raise AgentLoopError("已到工具轮数上限，模型仍要求调用工具")
