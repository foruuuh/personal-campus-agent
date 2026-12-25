"""只对空输入和凭据格式做前置保护。自然语言的用途由 MemoryAgent 判断。"""

import re
from dataclasses import dataclass, field

from app.memory.schemas import Extraction, IntentKind


@dataclass(frozen=True)
class MemoryIntent:
    kind: IntentKind
    source: str = field(default="", repr=False)


# 明文密钥不应再单独发送给提取模型。这不代替聊天接口的输入保护。
_CREDENTIAL = re.compile(
    r"(?<![a-z0-9])sk-[a-z0-9_-]{16,}"
    r"|(?:api[_-]?key|password|密码|密钥|验证码|口令)\s*[:：=是为]\s*\S+"
    r"|(?:身份证号?|学号|手机号|银行卡号?)\s*[:：=是为]?\s*[a-z0-9]{5,}",
    re.IGNORECASE,
)


def skip_extraction(question: str) -> MemoryIntent | None:
    if not question.strip():
        return MemoryIntent("none")
    if _CREDENTIAL.search(question):
        return MemoryIntent("blocked")
    return None


def plan_intent(question: str, result: Extraction | None = None) -> MemoryIntent:
    """无结构化结果时不猜测意图。只有待核验的本人事实才携带原始证据。"""
    if skipped := skip_extraction(question):
        return skipped
    if result is None:
        return MemoryIntent("none")
    return MemoryIntent(result.intent, question if result.intent in ("facts", "mixed") else "")
