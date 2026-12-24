import json
import logging
from collections.abc import Callable

import instructor
from instructor.core import Hooks
from openai import APIConnectionError, APIStatusError, OpenAI, OpenAIError
from pydantic import BaseModel, ValidationError

from app.answer_review import (
    INSTRUCTION as REVIEW_INSTRUCTION,
    PROPOSAL_INSTRUCTION,
    ProposedChange,
    Verdict,
)
from openai.types.chat import ChatCompletion

from app.core.budget import ContextBudget, ContextOverflow, fit_request, request_cost
from app.core.config import settings
from app.llm.retry import request_with_retry
from app.memory.schemas import LiveExtraction
from app.tool_calling import AgentLoopError, registry, run_with_tools
from app.tool_registry import ToolRegistry

logger = logging.getLogger("campus.trace")
budget = ContextBudget()
client = OpenAI(
    api_key=settings.llm_api_key.get_secret_value(),
    base_url=settings.llm_base_url,
    timeout=30.0,
    max_retries=0,  # 聊天的网络重试和记忆的结构纠错分别控制。
)


def _memory_completion(**options) -> ChatCompletion:
    """只把正常结束的文本交给 Instructor，拒绝截断、工具请求和拒答。"""
    # Instructor 会追加结构定义，纠错时还会附带上次的输出。逐次检查真实请求。
    if request_cost(options["messages"]) + options["max_tokens"] > budget.context_tokens:
        raise ContextOverflow("提取请求已超出预算，本轮跳过提取。")
    response = client.chat.completions.create(**options)
    if not response.choices or response.choices[0].finish_reason != "stop":
        raise ValueError("记忆提取未完整结束")
    message = response.choices[0].message
    if message.tool_calls or message.function_call or message.refusal or not message.content:
        raise ValueError("记忆提取需要 JSON 文本")
    return response


def _trace_parse_error(_error, *, attempt_number, **_):
    # 异常文本可能含有个人资料，只记录次数。
    logger.info("[Memory Agent] Instructor · 第 %d 次结构校验未通过", attempt_number)


# 只包装提取函数。共享的 SDK 客户端仍可直接用于聊天和工具调用。
_extract = instructor.patch(create=_memory_completion, mode=instructor.Mode.JSON)
_hooks = Hooks()
_hooks.on("parse:error", _trace_parse_error)


def request_extraction(instruction: str, question: str) -> LiveExtraction:
    """只读提取。Instructor 注入结构定义，校验失败时最多请求一次更正。"""
    return _extract(
        response_model=LiveExtraction,
        max_retries=1,
        hooks=_hooks,
        model=settings.llm_model,
        messages=[
            {"role": "system", "content": instruction},
            {"role": "user", "content": question},
        ],
        extra_body={"thinking": {"type": "disabled"}},
        temperature=0,
        max_tokens=min(2048, budget.reply_tokens),  # 多项候选还要附上逐字段的条件决策。
        timeout=12.0,
        stream=False,
    )


def review_answer(payload: str, current: Callable[[], bool]) -> Verdict | None:
    return _review(payload, current, REVIEW_INSTRUCTION, Verdict)


def review_proposal(payload: str, current: Callable[[], bool]) -> ProposedChange | None:
    return _review(payload, current, PROPOSAL_INSTRUCTION, ProposedChange)


def _review[T: BaseModel](
    payload: str, current: Callable[[], bool], instruction: str, schema: type[T]
) -> T | None:
    """同一提供商的独立只读请求。既不注册工具，也不发送本机回执和未授权字段。"""
    messages = [
        {"role": "system", "content": instruction},
        {"role": "user", "content": payload},
    ]
    limit = min(768, budget.reply_tokens)
    if request_cost(messages) + limit > budget.context_tokens:
        # 公文正文和本轮工具结果优先于旧对话。只移走完整的旧问答，不更改证据编号。
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            return None
        history = data.get("history") if isinstance(data, dict) else None
        if not isinstance(history, list):
            return None
        while request_cost(messages) + limit > budget.context_tokens:
            if len(history) < 2 or [m["role"] for m in history[:2]] != ["user", "assistant"]:
                return None
            del history[:2]
            messages[1]["content"] = json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def send():
        if not current():
            raise AgentLoopError("会话或授权已变化，请重新提问。")
        return client.chat.completions.create(
            model=settings.llm_model,
            messages=messages,
            response_format={"type": "json_object"},
            temperature=0,
            stream=False,
            timeout=15.0,
            max_tokens=limit,
            extra_body={"thinking": {"type": "disabled"}},
        )

    try:
        response = request_with_retry(send)
        if response.choices and response.choices[0].finish_reason == "stop":
            return schema.model_validate_json(response.choices[0].message.content or "")
    except (OpenAIError, ValidationError):
        logger.warning("[Review] 未取得有效的核验结果")
    return None


def request_memory_json(instruction: str, question: str) -> str:
    """为仍需 JSON 字符串的旧调用者保留接口。"""
    return request_extraction(instruction, question).model_dump_json()


def _stream(options: dict, on_delta: Callable[[str], None]) -> dict:
    """SDK 合并分片。只预览正文，完整的函数请求仍由 Agent Loop 校验并执行。"""
    visible = False
    calling = False
    try:
        with client.chat.completions.stream(**options) as stream:
            for event in stream:
                if event.type == "tool_calls.function.arguments.delta":
                    calling = True
                    if visible:
                        on_delta("")  # 收回工具调用前的临时说明。
                        visible = False
                elif event.type == "content.delta" and event.delta and not calling:
                    visible = True
                    on_delta(event.delta)
            response = stream.get_final_completion()
    except (APIConnectionError, APIStatusError) as exc:
        if visible:
            # 已经给用户看过部分结果，此时自动重试会重复输出。
            raise AgentLoopError("回复传输中断") from exc
        raise

    if not response.choices:
        raise AgentLoopError("模型没有返回候选回复")
    choice = response.choices[0]
    message = choice.message
    expected = "tool_calls" if message.tool_calls else "stop"
    if choice.finish_reason != expected or message.function_call or message.refusal:
        raise AgentLoopError("模型未完整结束本轮回复")
    # SDK 解析后的对象还包含 parsed_arguments、index 等，不能原样回传。
    return message.model_dump(
        include={
            "role": True,
            "content": True,
            "tool_calls": {
                "__all__": {"id": True, "type": True, "function": {"name", "arguments"}}
            },
        },
        exclude_none=True,
    )


def _request(messages, tool_choice, tools: ToolRegistry, on_delta=None):
    schemas = tools.schemas()
    options = {
        "model": settings.llm_model,
        "messages": fit_request(messages, schemas, budget),
        "max_tokens": budget.reply_tokens,
        "extra_body": {"thinking": {"type": "disabled"}},
    }
    if schemas:
        options.update(tools=schemas, tool_choice=tool_choice)

    def send():
        if not tools.permissions.current():
            raise AgentLoopError("授权已变化，已停止本轮请求。")
        if on_delta is not None:
            return _stream(options, on_delta)
        return client.chat.completions.create(stream=False, **options)

    response = request_with_retry(send)
    if on_delta is not None:
        return response

    if not response.choices:
        raise ValueError("模型没有返回候选回复")

    choice = response.choices[0]
    expected = "tool_calls" if choice.message.tool_calls else "stop"
    if choice.finish_reason != expected or choice.message.function_call or choice.message.refusal:
        raise AgentLoopError("模型未完整结束本轮回复")
    return choice.message.model_dump(
        include={"role", "content", "tool_calls"},
        exclude_none=True,
    )


def generate_reply(
    messages: list[dict[str, str]],
    *,
    tools: ToolRegistry = registry,
    on_delta: Callable[[str], None] | None = None,
) -> str:
    buffered = False

    def request(context, tool_choice):
        nonlocal buffered
        if on_delta is None or not tools.hold_preview():
            return _request(context, tool_choice, tools, on_delta)

        buffered = True
        # 仍逐片检查取消，未核验的候选正文不进入界面。最终由桌面已有的分帧渲染器展示。
        return _request(context, tool_choice, tools, lambda _: tools.permissions.check_cancelled())

    answer = run_with_tools(messages, request, tools=tools)
    if buffered and on_delta is not None and tools.local_reply is None:
        on_delta(answer)
    return answer
