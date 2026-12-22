"""纯函数校验层。只处理用户原话和已解析的模型候选。"""

import re

from pydantic import ValidationError

from app.db.models import EducationLevel
from app.memory.extractor import (
    clock_evidence,
    degree_in_grade,
    duration_evidence,
    explicit_save,
    extract_source,
    habit_evidence,
    preference_values,
    supports_profile,
    temporary_scope,
)
from app.memory.intent import MemoryIntent, plan_intent, skip_extraction
from app.memory.recall import is_profile_lookup
from app.memory.schemas import (
    PREFERENCES,
    Extraction,
    MemoryDraft,
    MemoryField,
    ProfileMemory,
    StudyPreferences,
)


def may_have_facts(source: str) -> bool:
    """旧版无决策协议的预筛。默认 MemoryAgent 不使用这里的句式白名单。"""
    if not source or is_profile_lookup(source):
        return False
    if all(temporary_scope(sentence) for sentence in source.split("。")):
        return False  # 仅限某天的设置由显式工具处理。
    if re.search(r"(?:查|看|读|告诉我).{0,6}(?:已?保存的|档案里)", source):
        return False
    if explicit_save(source):
        return True
    return ("我" in source or "咱" in source) and bool(
        habit_evidence(source)
        or re.search(
            r"[我咱]叫|叫我|喊我|我(?:现在|目前)?(?:是|在|读|就读|主修|念|来自|学的是|[大研硕博][一二三四五1-5])"
            r"|名字|称呼|姓名|外号|昵称|学校|学院|专业|大学|学历|年级|研究|主攻|方向|课题",
            source,
        )
    )


def _profile_value(
    key: str, value: int | str, quote: str, source: str, known: dict
) -> int | str | None:
    if key == "education_level":
        if not isinstance(value, str) or value not in EducationLevel:
            return None
        value = EducationLevel(value)
    elif key == "grade":
        if not isinstance(value, int) or not 1 <= value <= 9:
            return None
    elif (
        not isinstance(value, str) or not value.isprintable() or not 1 <= len(value.strip()) <= 120
    ):
        return None
    if not supports_profile(quote, {key: value}) or not supports_profile(source, {key: value}):
        return None
    if key in known:
        return value if known[key] == value else None
    # 规则没有解析出完整资料时，仍须有对应字段的语境，不能把名字用作专业。
    cues = {
        "major": r"专业|主修|学的是|就读于",
        "research_direction": r"研究(?!生)|主攻|课题|方向|科研",
        "university": r"大学|学校|院校",
        "college": r"学院|院系",
    }
    if key in cues:
        parts = re.split(r"[，,。；;]", quote)
        # “我在读研究生，想学人工智能方向的课程”不能证明当前的研究方向。
        if not any(
            re.search(cues[key], part)
            and "".join(value.split()) in part
            and not re.search(r"想学|想读|希望|感兴趣|想了解|准备报考", part)
            for part in parts
        ):
            return None
    return value


def _preference_matches(key: str, value: int | str, quote: str, known: dict) -> bool:
    if key in known:
        # 识别到标准表达时不允许交换专注和休息，也不允许改写数字。
        return known[key] == value and preference_values(quote).get(key) == value
    if key == "study_end" or not isinstance(value, int) or not 1 <= value <= 240:
        return False
    # 允许语义模型理解“看书/放松”等说法。只认对应分句中唯一且可换算的时长。
    cue = r"看书|读书|自习|复习|刷题|做题" if key == "focus_minutes" else r"放松|休整|喘口气|停下来"
    parts = [s for s in re.split(r"[，,。；;]", quote) if re.search(cue, s)]
    return len(parts) == 1 and duration_evidence(parts[0]) == {value}


def _evidence(quote: str, source: str) -> str:
    """取原始引文和安全语句的交集。不能把第三人、过去或临时值拼回证据。"""
    parts = []
    for sentence in source.split("。"):
        if not sentence or temporary_scope(sentence):
            continue
        if sentence in quote:
            parts.append(sentence)
        else:
            parts.extend(s for s in re.split(r"[。！!]", quote) if s and s in sentence)
    return "。".join(parts)


def validate_candidates(question: str, raw: str) -> MemoryDraft:
    """模型的否决不能被正则补回。原话、语义、类型、范围和冲突检查必须同时通过。"""
    extraction = Extraction.model_validate_json(raw)
    if extraction.decisions is not None:
        if skip_extraction(question) is not None:
            return MemoryDraft()
        return validate_extraction(question, MemoryIntent("facts", question), extraction)[1]
    intent = plan_intent(question)
    if not may_have_facts(intent.source):
        return MemoryDraft()
    return validate_extraction(question, intent, extraction)[1]


def _grounded_value(key: MemoryField, value: str | int, quote: str) -> int | str | None:
    """有逐字段决策时，验证原文能否给出这个值。语义归类由提取模型负责。"""
    schema = StudyPreferences if key in PREFERENCES else ProfileMemory
    try:
        checked = getattr(schema.model_validate({key: value}), key)
    except ValidationError:
        return None

    if key == "study_end":
        supported = checked in clock_evidence(quote)
    elif key in PREFERENCES:
        # 有明确成对的单位时，仍防止专注与休息数值对调。其它表达只做单位换算。
        paired = preference_values(quote)
        if {"focus_minutes", "break_minutes"} <= paired.keys():
            supported = paired[key] == checked
        else:
            supported = checked in duration_evidence(quote) or paired.get(key) == checked
    elif key in ("education_level", "grade"):
        supported = (key != "grade" or checked <= 9) and supports_profile(quote, {key: checked})
    else:
        # 称呼、院系、研究方向等只允许原文中的连续文本，拒绝占位称呼。
        supported = checked != "我" and "".join(checked.split()) in quote
    return checked if supported else None


def validate_extraction(
    question: str, intent: MemoryIntent, result: Extraction
) -> tuple[MemoryIntent, MemoryDraft]:
    intent, draft, _ = check_evidence(question, intent, result)
    return intent, draft


def check_evidence(
    question: str, intent: MemoryIntent, result: Extraction
) -> tuple[MemoryIntent, MemoryDraft, dict[MemoryField, int | str]]:
    """只用于比对的字段与待写草稿隔离。即使模型给出写入动作也不能保存未核实的事实。"""
    if result.intent not in ("facts", "mixed"):
        return MemoryIntent(result.intent), MemoryDraft(), {}
    source = intent.source
    if result.intent == "mixed":
        intent = MemoryIntent("mixed", source)
    original = "".join(question.split())
    # 仅兼容旧的纯提取响应。新协议不在本地再提取一份资料与模型争夺决定权。
    legacy = result.decisions is None
    known = extract_source(source) if legacy else None
    profile, preferences = {}, {}
    grade_quote = ""
    seen = set()
    review_only = {}
    for item in result.candidates:
        quote = "".join(item.evidence.split()).strip("。！？!?")
        if not quote or quote not in original:
            continue
        if legacy:
            profile_quote = _evidence(quote, source)
            preference_quote = _evidence(quote, habit_evidence(source))
            if not profile_quote:
                continue
        for key, value in item.values.items():
            target = preferences if key in PREFERENCES else profile
            if key in seen:
                target.pop(key, None)  # 同一字段多份决策，保守跳过。
                review_only.pop(key, None)
                continue
            seen.add(key)
            if item.subject != "self" or item.duration == "temporary":
                continue
            plan = result.decisions.get(key) if result.decisions else None
            eligible = (
                item.certainty == "confirmed" and item.duration == "long_term" and item.should_save
            )
            review = plan and plan.missing != "ADD" and plan.different != "UPDATE"
            if not eligible and not review:
                continue
            if not legacy:
                checked = _grounded_value(key, value, quote)
                if checked is None:
                    continue
            elif key in PREFERENCES:
                if not preference_quote or not _preference_matches(
                    key, value, preference_quote, known.preferences
                ):
                    continue
                checked = value
            else:
                checked = _profile_value(key, value, profile_quote, source, known.profile)
                if checked is None:
                    continue
            if review:
                review_only[key] = checked
                continue
            target[key] = checked
            if legacy and key == "grade":
                grade_quote = profile_quote
    # 仅旧存档展开“大二”等复合词。新响应要求模型对学历单独给出决策。
    if (
        result.decisions is None
        and "grade" in profile
        and not any("education_level" in c.values for c in result.candidates)
    ):
        level = degree_in_grade(grade_quote, profile["grade"])
        if level and level == known.profile.get("education_level", level):
            profile["education_level"] = level
    return intent, MemoryDraft(profile, preferences), review_only
