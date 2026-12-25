"""兼容已有的语义提取接口。新代码直接使用 MemoryAgent 和 schemas。"""

from app.memory.agent import INSTRUCTION, MemoryAgent, SemanticRequest
from app.memory.evidence import validate_candidates
from app.memory.intent import MemoryIntent
from app.memory.schemas import PREFERENCES, Candidate, Extraction, MemoryDraft, MemoryField

__all__ = [
    "Candidate",
    "Extraction",
    "MemoryField",
    "PREFERENCES",
    "MemoryDraft",
    "INSTRUCTION",
    "SemanticRequest",
    "validate_candidates",
    "semantic_draft",
    "decide_memory",
]


def semantic_draft(question: str, request: SemanticRequest) -> MemoryDraft:
    return MemoryAgent(request, require_decisions=False).analyze(question).draft


def decide_memory(
    question: str, intent: MemoryIntent, request: SemanticRequest
) -> tuple[MemoryIntent, MemoryDraft]:
    """回放旧存档时保留已声明的禁用状态，不再根据句式推断。"""
    if intent.kind in ("blocked", "material"):
        return intent, MemoryDraft()
    result = MemoryAgent(request, require_decisions=False).analyze(question)
    return result.intent, result.draft
