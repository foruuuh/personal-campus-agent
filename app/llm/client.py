from openai import OpenAI

from app.core.config import settings
from app.tool_calling import registry, run_with_tools
from app.tool_registry import ToolRegistry

client = OpenAI(
    api_key=settings.llm_api_key.get_secret_value(),
    base_url=settings.llm_base_url,
    timeout=30.0,
    max_retries=0,
)


def _request(messages, tool_choice, tools: ToolRegistry):
    response = client.chat.completions.create(
        model=settings.llm_model,
        messages=messages,
        tools=tools.schemas(),
        tool_choice=tool_choice,
        extra_body={"thinking": {"type": "disabled"}},
        stream=False,
    )

    if not response.choices:
        raise ValueError("模型没有返回候选回复")

    return response.choices[0].message.model_dump(
        include={"role", "content", "tool_calls"},
        exclude_none=True,
    )


def generate_reply(messages: list[dict[str, str]], *, tools: ToolRegistry = registry) -> str:
    def request(context, tool_choice):
        return _request(context, tool_choice, tools)

    return run_with_tools(messages, request, tools=tools)
