"""兼容已有的语义提取接口。新代码直接使用 MemoryAgent 和 schemas。"""

from app.memory.agent import INSTRUCTION, MemoryAgent, SemanticRequest, decide_memory
from app.memory.evidence import may_have_facts, validate_candidates
from app.memory.schemas import PREFERENCES, Candidate, Extraction, MemoryDraft, MemoryField

__all__ = [
    "Candidate",
    "Extraction",
    "MemoryField",
    "PREFERENCES",
    "MemoryDraft",
    "INSTRUCTION",
    "SemanticRequest",
    "may_have_facts",
    "validate_candidates",
    "semantic_draft",
    "decide_memory",
]


def semantic_draft(question: str, request: SemanticRequest) -> MemoryDraft:
    return MemoryAgent(request, require_decisions=False).analyze(question).draft
