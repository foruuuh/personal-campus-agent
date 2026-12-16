from openai import OpenAI

from app.core.config import settings


client = OpenAI(
    api_key=settings.llm_api_key.get_secret_value(),
    base_url=settings.llm_base_url,
    timeout=30.0,
    max_retries=0,
)


def generate_reply(
    messages: list[dict[str, str]]
) -> str:

    response = client.chat.completions.create(
        model=settings.llm_model,
        messages=messages,
        stream=False,
    )

    if not response.choices:
        raise ValueError("模型没有返回候选回复")

    content = response.choices[0].message.content

    if not content or not content.strip():
        raise ValueError("模型返回了空内容")

    return content