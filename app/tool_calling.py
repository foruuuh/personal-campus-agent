import json

from pydantic import BaseModel, ConfigDict, Field, ValidationError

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

STUDY_TOOL = {
    "type": "function",
    "function": {
        "name": "study_time",
        "description": (
            "计算学习、休息和总耗时，单位为分钟。"
            "需要学习段数、每段学习分钟数、段间休息分钟数。"
            "最后一段后不休息。参数缺失时先询问用户。"
        ),
        "parameters": StudyArgs.model_json_schema(),
    },
}

def execute_tool(call: dict) -> str:
    fn = call["function"]

    if call["type"] != "function" or fn["name"] != "study_time":
        raise ValueError("未注册的工具")

    try:
        args = StudyArgs.model_validate_json(
            fn["arguments"]
        )

    except ValidationError:
        return "参数无效，请向用户确认学习段数、每段时长和休息时长。"

    result = study_time(args)

    return json.dumps(result)

def run_with_tools(messages, request) -> str:
    reply = request(messages, tool_choice="auto")
    calls = reply.get("tool_calls") or []

    if calls:
        context = [*messages, reply]

        for call in calls:
            context.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": execute_tool(call),
            })

        reply = request(context, tool_choice="none")

    text = reply.get("content") or ""

    if reply.get("tool_calls") or not text.strip():
        raise ValueError("模型未返回最终文本")

    return text.strip()