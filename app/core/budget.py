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


def fit_request(messages, schemas, budget):
    """工具循环中只能让出较早的历史。当前问题及其整组工具调用不可拆开。"""
    last = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=0)
    first = int(bool(messages) and messages[0]["role"] == "system")
    cost = request_cost(messages, schemas)
    start = first
    while cost > budget.available and start < last:
        cost -= estimate(messages[start]) + 4
        start += 1
        if start < last and messages[start]["role"] == "assistant":
            cost -= estimate(messages[start]) + 4
            start += 1
    if cost > budget.available:
        raise ContextOverflow("本轮输入和工具结果已超过上下文预算，请拆分问题或缩小查询范围。")
    return messages[:first] + messages[start:] if start > first else messages
