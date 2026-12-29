"""模型上下文预算。独立加载，不要求离线模式配置 API 密钥。"""

import json
import re
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]


class ContextBudget(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )
    context_tokens: int = Field(default=32768, ge=512)
    reply_tokens: int = Field(default=2048, ge=64)

    @model_validator(mode="after")
    def validate_window(self):
        if self.reply_tokens >= self.context_tokens:
            raise ValueError("REPLY_TOKENS 应小于 CONTEXT_TOKENS")
        return self

    @property
    def available(self):
        return self.context_tokens - self.reply_tokens


def estimate(value) -> int:
    """估算而非绑定单一模型的分词器。中文逐字计，英文按约 3 字符，计入结构开销。"""
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    )
    text = re.sub(r"[a-zA-Z0-9_]{2,}", lambda m: "x" * ((len(m[0]) + 2) // 3), text)
    return len(text) + sum(ord(c) > 0xFFFF for c in text)


def request_cost(messages, schemas=()) -> int:
    return 16 + sum(estimate(m) + 4 for m in messages) + (estimate(schemas) if schemas else 0)


class ContextOverflow(ValueError):
    pass


def compact_results(
    candidates: dict[int, tuple[str, ...]], excess: int, *, nested: bool = False
) -> dict[int, str]:
    """按工具提供的层级缩减结果。优先处理收益最大的一项，保留每条调用的身份。"""

    def cost(text):
        # 消息字段会被转义一次。审阅、重新规划还要将包含结果的 JSON 再装入消息。
        encoded = json.dumps(text, ensure_ascii=False)
        return estimate(json.dumps(encoded, ensure_ascii=False) if nested else encoded)

    sizes = {i: cost(versions[0]) for i, versions in candidates.items()}
    updates = {}
    for level in range(1, max(map(len, candidates.values()), default=0)):
        savings = []
        for i, versions in candidates.items():
            if level < len(versions):
                size = cost(versions[level])
                if size < sizes[i]:
                    savings.append((sizes[i] - size, i))
        for saved, i in sorted(savings, key=lambda item: -item[0]):
            updates[i] = candidates[i][level]
            sizes[i] -= saved
            excess -= saved
            if excess <= 0:
                return updates
    return updates


def dialogue(messages):
    """从已授权的主对话取历史和当前问题。工具结果和系统指令走各自的通道。"""
    question = max(i for i, message in enumerate(messages) if message["role"] == "user")
    first = int(messages[0]["role"] == "system")
    return messages[first:question], messages[question]["content"]


def next_history_index(messages, start, stop):
    """以一组问答为单位移出旧历史。摘要、操作观察可以是独立的 assistant 消息。"""
    end = start + 1
    if messages[start]["role"] == "user" and end < stop and messages[end]["role"] == "assistant":
        end += 1
    return end


def fit_request(messages, schemas, budget, *, executions=(), evidence=None):
    """只更换工具自己提供的公开结果版本，保留当前问题及完整调用链。"""
    last = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=0)
    first = int(bool(messages) and messages[0]["role"] == "system")
    cost = request_cost(messages, schemas)
    if cost > budget.available and executions:
        # 不同轮的模型可能复用 call_id。匹配时也核对原始内容，避免串用结果。
        views = {(e.call_id, e.result.content): e.result for e in executions if e.result.compact}
        candidates = {}
        for i in range(last + 1, len(messages)):
            msg = messages[i]
            if msg["role"] == "tool":
                result = views.get((msg["tool_call_id"], msg["content"]))
                if result:
                    candidates[i] = (result.content, *result.compact)
        updates = compact_results(candidates, cost - budget.available)
        if updates:
            messages = list(messages)
            for i, content in updates.items():
                messages[i] = {**messages[i], "content": content}
            cost = request_cost(messages, schemas)
    start = first
    while cost > budget.available and start < last:
        end = next_history_index(messages, start, last)
        cost -= sum(estimate(m) + 4 for m in messages[start:end])
        start = end
    if cost > budget.available:
        raise ContextOverflow("本轮输入和工具结果已超过上下文预算，请拆分问题或缩小查询范围。")
    if evidence is not None:
        # 只有预算已满足时，才让本轮实际携带的结果参与后续去重和引用。
        delivered = evidence.deliver(executions, messages[last + 1 :])
        return messages[:first] + messages[start : last + 1] + delivered
    return messages[:first] + messages[start:] if start > first else messages
