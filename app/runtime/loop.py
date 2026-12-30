"""单一调度器。工具负责产生观察或回执，只有本轮控制器可以决定何时收尾。"""

import json
import logging
from collections.abc import Callable
from time import monotonic

from pydantic import ValidationError

from app.core.budget import ContextOverflow
from app.runtime.events import Kind, RunStatus
from app.runtime.output import CHAT, DONE, INFO, RECEIPT_GUIDE, ApprovedBody
from app.runtime.permissions import PermissionManager
from app.runtime.review.protocol import GuideDraft
from app.runtime.state import RunState
from app.tools.executor import AgentLoopError, ToolExecutor, validate_calls
from app.tools.registry import ToolRegistry

logger = logging.getLogger("campus.trace")


class AgentLoop:
    def __init__(
        self,
        request: Callable,
        tools: ToolRegistry,
        *,
        max_tool_rounds: int = 8,
        timeout: float = 180,
    ):
        if max_tool_rounds < 0:
            raise ValueError("工具轮数不能为负数")
        if timeout <= 0:
            raise ValueError("超时必须为正数")
        self.request = request
        self.tools = tools
        self.max_tool_rounds = max_tool_rounds
        self.timeout = timeout

    def run(self, messages: list[dict]) -> str:
        tools = self.tools
        if tools.run.rounds or tools.run.status != RunStatus.RUNNING:
            # 独立复用只读工具注册表时，每个问题仍有自己的记录和缓存。
            tools.run = RunState()
        run = tools.run
        deadline = monotonic() + self.timeout

        def checkpoint():
            if not tools.permissions.current():
                raise AgentLoopError("会话或授权已变化，请重新提问。")
            if monotonic() >= deadline:
                raise AgentLoopError("本轮运行已超时，请稍后重试。")

        try:
            answer = self._drive(list(messages), checkpoint)
            run.body = answer
            run.complete()
            return run.render(answer)
        except Exception as exc:
            run.fail(cancelled=isinstance(exc, InterruptedError))
            raise

    def _drive(self, context, checkpoint) -> str:
        tools = self.tools
        run = tools.run
        corrected = False
        scope = None
        executor = ToolExecutor(tools, checkpoint)
        previous = None
        finish = False
        fallback = "本轮未能整理出可核验的办事要点。"
        for step in range(self.max_tool_rounds + 1):
            checkpoint()
            at_limit = step == self.max_tool_rounds
            final_only = at_limit or finish or not tools.has_available_tools
            run.rounds += 1
            logger.info("\n[Agent Loop] 第 %d 次模型请求", run.rounds)
            tools.emit(Kind.THINKING, text=str(run.rounds))
            request_context = context
            if run.receipts and tools.output.review and context[0].get("role") == "system":
                system = {**context[0], "content": context[0]["content"] + RECEIPT_GUIDE}
                request_context = [system, *context[1:]]
            if not corrected and run.executions and tools.output.brief:
                if brief := tools.output.brief():
                    # 模型主动选择概览。只对本次生成替换指令，补证时仍能使用完整对话。
                    run.synthesizing = final_only = True
                    request_context = [{"role": "system", "content": brief}, *context[1:]]
            # 预算检查发生在发送前。先让模型用已查结果收尾，绝不重放已执行的工具。
            closing_for_budget = False
            while True:
                try:
                    reply = self.request(
                        request_context, tool_choice="none" if final_only else "auto"
                    )
                    break
                except ContextOverflow:
                    checkpoint()
                    if not run.executions:
                        raise
                    if not final_only:
                        logger.info("[Agent Loop] 工具结果已接近预算，移除工具定义后综合作答")
                        closing_for_budget = final_only = True
                        continue
                    if tools.output.on_overflow and (observed := tools.output.on_overflow()):
                        checkpoint()
                        tools.emit(Kind.REVIEW, status="evidence")
                        return observed.text
                    raise
            checkpoint()
            calls = reply.get("tool_calls")
            if calls is not None and not isinstance(calls, list):
                raise AgentLoopError("模型返回的工具调用列表无效")
            if calls:
                if final_only:
                    if at_limit:
                        raise AgentLoopError("已到工具轮数上限，模型仍要求调用工具")
                    validate_calls(calls, tools)
                    raise AgentLoopError("已要求直接回答，模型仍要求调用工具")
                if scope is not None and any(
                    c.function.name not in scope for c in validate_calls(calls, tools)
                ):
                    raise AgentLoopError("补查超出本轮操作范围，已停止。")
                batch = executor.execute_batch(calls)
                context = [*context, reply, *batch.messages]
                observation = (batch.signature, tuple(m["content"] for m in batch.messages))
                finish = batch.cached_only or observation == previous
                previous = observation
                continue

            text = reply.get("content")
            if not isinstance(text, str) or not text.strip():
                raise AgentLoopError("模型未返回最终文本")
            text = text.strip()
            if run.synthesizing:
                try:
                    points = GuideDraft.model_validate_json(text).points
                except ValidationError:
                    run.fail(unverified=True)
                    return fallback
                text = "\n".join(f"- {point}" for point in points)
            if text == DONE:
                if run.receipts:
                    return ""
                # 历史中的回执不能结束新请求。只允许未执行过工具的请求重新规划一次。
                if (
                    not corrected
                    and not final_only
                    and not run.executions
                    and tools.output.review
                    and context
                    and context[0].get("role") == "system"
                ):
                    corrected = True
                    note = "\n本轮尚无操作回执。请根据当前委托调用工具，或直接回答信息问题。"
                    context[0] = {**context[0], "content": context[0]["content"] + note}
                    continue
                raise AgentLoopError("本轮没有本机回执")
            if run.receipts and tools.output.review:
                if all(e.result.local_reply for e in run.executions) and not text.startswith(INFO):
                    return ""
                text = text.removeprefix(INFO).strip()
            direct = text.startswith(CHAT) and tools.output.direct(bool(run.executions))
            text = text.removeprefix(CHAT).strip()
            if not text:
                raise AgentLoopError("模型没有提供回答正文")
            if direct or not tools.output.review:
                return text
            issue = tools.output.review(text)
            checkpoint()
            if isinstance(issue, ApprovedBody):
                return issue.text
            if not issue:
                return text
            if (
                not issue.correction
                or corrected
                or at_limit
                or closing_for_budget
                or not tools.has_available_tools
            ):
                if issue.verified_alternative is not None:
                    # 丢弃未通过的草稿。可直接展示的工具事实仍进入本轮对话和历史。
                    tools.emit(Kind.REVIEW, status="evidence")
                    return issue.verified_alternative.text
                tools.emit(Kind.REVIEW, status="fallback")
                run.fail(unverified=True)
                return issue.fallback

            # 核验最多引导一次补充，复用同一执行器和防重记录。核验器无权发起写入。
            corrected = True
            # 被退回的草稿不能在纠偏时用闲聊标记跳过核验或提前流出。
            tools.output.allow_chat = False
            scope = issue.scope
            finish = scope == frozenset()
            if scope is not None:
                tools.restrict_to(*scope)
            if not context or context[0].get("role") != "system":
                raise AgentLoopError("缺少本轮系统消息")
            run.synthesizing = bool(issue.synthesis)
            finish = finish or run.synthesizing
            fallback = issue.fallback
            instruction = issue.synthesis if run.synthesizing else context[0]["content"]
            system = {**context[0], "content": instruction + "\n" + issue.correction}
            context = [system, *context[1:]]
            if issue.unsupported:
                # 保留原始用户问题，错误片段只以助手自己的草稿身份出现，不进入归档。
                last = max(i for i, msg in enumerate(context) if msg["role"] == "user")
                context.insert(
                    last,
                    {
                        "role": "assistant",
                        "content": "【未通过核验的草稿片段，需更正或省略】\n"
                        + json.dumps(issue.unsupported, ensure_ascii=False),
                    },
                )
            if lookup := issue.lookup:
                call = validate_calls([lookup], tools)[0]
                if tools.changes_state(call.function.name) or (
                    scope is not None and call.function.name not in scope
                ):
                    raise AgentLoopError("核验仅支持只读补查。")
                batch = executor.execute_batch([lookup])
                context.extend([{"role": "assistant", "tool_calls": [lookup]}, *batch.messages])
        raise AgentLoopError("本轮未得到最终回复")


def build_registry(permissions: PermissionManager | None = None) -> ToolRegistry:
    return ToolRegistry(permissions)


def run_with_tools(
    messages: list[dict],
    request: Callable,
    *,
    max_tool_rounds: int = 8,
    tools: ToolRegistry | None = None,
) -> str:
    return AgentLoop(
        request, tools if tools is not None else build_registry(), max_tool_rounds=max_tool_rounds
    ).run(messages)
