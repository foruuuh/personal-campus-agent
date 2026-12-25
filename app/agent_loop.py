"""单次用户请求内的模型决策循环。工具和模型之间只交换公开消息。"""

import logging
from collections.abc import Callable
from time import monotonic

from app.events import Kind
from app.tool_executor import AgentLoopError, ToolExecutor, validate_calls
from app.tool_registry import ToolRegistry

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
        if self.tools.local_reply is not None:
            return self.tools.local_reply
        deadline = monotonic() + self.timeout

        def checkpoint():
            if not self.tools.permissions.current():
                raise AgentLoopError("会话或授权已变化，请重新提问。")
            if monotonic() >= deadline:
                raise AgentLoopError("本轮运行已超时，请稍后重试。")

        self.tools.executions.clear()
        corrected = False
        plan = None
        executor = ToolExecutor(self.tools, checkpoint)
        context = list(messages)
        previous = None
        finish = False
        for step in range(self.max_tool_rounds + 1):
            checkpoint()
            if plan and self.tools.executions:
                last = self.tools.executions[-1].result
                if last.is_error and last.recovery_error:
                    self.tools.emit(Kind.REVIEW, status="fallback")
                    return last.recovery_error
            at_limit = step == self.max_tool_rounds
            final_only = at_limit or finish or not self.tools.has_available_tools
            logger.info("\n[Agent Loop] 第 %d 次模型请求", step + 1)
            self.tools.emit(Kind.THINKING, text=str(step + 1))
            if plan and not final_only:
                self.tools.emit(Kind.REVIEW, status="plan")
            reply = self.request(context, tool_choice="none" if final_only else plan or "auto")
            checkpoint()
            calls = reply.get("tool_calls")
            if calls is None or calls == []:
                text = reply.get("content")
                if not isinstance(text, str) or not text.strip():
                    raise AgentLoopError("模型未返回最终文本")
                if self.tools.check_draft:
                    issue = self.tools.check_draft(text.strip())
                    checkpoint()
                    if issue:
                        # 保留已执行的只读结果，丢弃草稿。写入、拒绝和授权变化均不可重放。
                        if (
                            not issue.correction
                            or corrected
                            or at_limit
                            or not self.tools.has_available_tools
                            or self.tools.receipt
                            or any(
                                e.result.status in {"saved", "cancelled"}
                                for e in self.tools.executions
                            )
                        ):
                            self.tools.emit(Kind.REVIEW, status="fallback")
                            return issue.fallback
                        corrected = True
                        # 相同查询连续出现时曾要求直接回答。核验指出新问题后仍可补查其他来源。
                        finish = False
                        system = {
                            **context[0],
                            "content": context[0]["content"] + "\n" + issue.correction,
                        }
                        context = [system, *context[1:]]
                        plan = issue.plan
                        if lookup := issue.lookup:
                            # 独立审阅器提出的只读补查也必须经正常的权限、参数和执行记录路径。
                            batch = executor.execute_batch([lookup])
                            if batch.local_reply is not None:
                                return batch.local_reply
                            context.extend(
                                [{"role": "assistant", "tool_calls": [lookup]}, *batch.messages]
                            )
                        continue
                return text.strip()
            if not isinstance(calls, list):
                raise AgentLoopError("模型返回的工具调用列表无效")
            if final_only:
                if at_limit:
                    raise AgentLoopError("已到工具轮数上限，模型仍要求调用工具")
                # 工具耗尽后仍需识别未知调用，保留上一项已完成操作的本机回执。
                validate_calls(calls, self.tools)
                raise AgentLoopError("已要求直接回答，模型仍要求调用工具")
            # 查询可能只是其中一步。沿用相同的工具范围直到本轮得到回执或回答。
            if plan:
                selected = validate_calls(calls, self.tools)
                if len(selected) != 1 or selected[0].function.name not in plan.names:
                    raise AgentLoopError("重新规划的工具不在允许范围内。")
            batch = executor.execute_batch(calls)
            if batch.local_reply is not None:
                return batch.local_reply
            # 每轮新建列表，保持已经交给客户端的请求快照不变。
            context = [*context, reply, *batch.messages]
            # 同样的参数产生新结果时允许继续，例如重试成功或任务进展变化。
            observation = (batch.signature, tuple(m["content"] for m in batch.messages))
            finish = batch.cached_only or observation == previous
            previous = observation

        raise AgentLoopError("本轮未得到最终回复")
