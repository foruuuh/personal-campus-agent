"""旧版调用入口。无模型时只返回空草稿，不在本地推断个人资料。"""

from app.memory.agent import MemoryAgent, SemanticRequest
from app.memory.schemas import MemoryDraft


def extract_memory(question: str, request: SemanticRequest | None = None) -> MemoryDraft:
    if request is None:
        return MemoryDraft()
    return MemoryAgent(request).analyze(question).draft
