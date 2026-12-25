"""只核对模型提议，不从原文补字段、补决策或改写意图。"""

from collections import Counter

from pydantic import ValidationError

from app.memory.intent import MemoryIntent, plan_intent
from app.memory.schemas import (
    PREFERENCES,
    Extraction,
    MemoryDraft,
    MemoryField,
    ProfileMemory,
    StudyPreferences,
)
from app.memory.values import clock_evidence, duration_evidence, grade_matches, level_matches


def grounded_value(
    key: MemoryField, value: str | int, quote: str, original: str
) -> int | str | None:
    """文字须可逐字定位。换算数值还要核对整句，防止截取 45 分钟中的 5 分钟。"""
    if not quote.strip() or quote not in original:
        return None
    schema = StudyPreferences if key in PREFERENCES else ProfileMemory
    try:
        checked = getattr(schema.model_validate({key: value}), key)
    except ValidationError:
        return None

    text = "".join(quote.split())
    if key == "study_end":
        supported = clock_evidence(text) == {checked} and checked in clock_evidence(
            "".join(original.split())
        )
    elif key in PREFERENCES:
        supported = duration_evidence(text) == {checked} and checked in duration_evidence(
            "".join(original.split())
        )
    elif key == "education_level":
        supported = level_matches(checked, text)
    elif key == "grade":
        supported = grade_matches(checked, text)
    else:
        supported = checked in quote and not (key == "name" and checked == "我")
    return checked if supported else None


def check_evidence(
    question: str, result: Extraction
) -> tuple[MemoryIntent, MemoryDraft, dict[MemoryField, int | str]]:
    intent = plan_intent(question, result)
    if not intent.source:
        return intent, MemoryDraft(), {}

    counts = Counter(key for item in result.candidates for key in item.values)
    profile, preferences, review_only = {}, {}, {}
    for item in result.candidates:
        if (
            item.subject != "self"
            or item.duration == "temporary"
            or item.evidence not in intent.source
        ):
            continue
        eligible = (
            item.certainty == "confirmed" and item.duration == "long_term" and item.should_save
        )
        for key, value in item.values.items():
            if counts[key] != 1:
                continue
            plan = result.decisions.get(key) if result.decisions else None
            review = plan and plan.missing != "ADD" and plan.different != "UPDATE"
            if not eligible and not review:
                continue
            quote = item.value_evidence.get(key, item.evidence)
            if quote not in item.evidence:
                continue
            checked = grounded_value(key, value, quote, intent.source)
            if checked is None:
                continue
            if review:
                review_only[key] = checked
            elif key in PREFERENCES:
                preferences[key] = checked
            else:
                profile[key] = checked
    return intent, MemoryDraft(profile, preferences), review_only


def validate_candidates(question: str, raw: str) -> MemoryDraft:
    """离线回放仅返回草稿，不执行授权或保存。"""
    return check_evidence(question, Extraction.model_validate_json(raw))[1]
