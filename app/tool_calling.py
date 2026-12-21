from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.tool_registry import Tool, ToolRegistry

class StudyArgs(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid"
    )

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

registry = ToolRegistry()

registry.register(
    Tool(
        name="study_time",
        description=(
            "计算学习、休息和总耗时，单位为分钟。"
            "需要学习段数、每段学习分钟数、段间休息分钟数。"
            "最后一段后不休息。参数缺失时先询问用户。"
        ),
        args_model=StudyArgs,
        handler=study_time,
    )
)


def run_with_tools(messages, request) -> str:
    reply = request(messages, tool_choice="auto")
    calls = reply.get("tool_calls") or []

    if calls:
        context = [*messages, reply]

        for raw in calls:
            call = ToolCall.model_validate(raw)

            fn = call.function

            context.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": registry.execute(
                    fn.name,
                    fn.arguments
                ),
            })

        reply = request(context, tool_choice="none")

    text = reply.get("content") or ""

    if reply.get("tool_calls") or not text.strip():
        raise ValueError("模型未返回最终文本")

    return text.strip()