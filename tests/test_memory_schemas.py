"""统一记忆结构的边界。模型输出、草稿、保存工具和存储彼此独立。"""

import json
from dataclasses import asdict, replace
from datetime import date
from typing import get_args

import pytest
from pydantic import ValidationError

from app.db.database import open_database
from app.db.models import EducationLevel
from app.memory import Extraction, MemoryDraft, MemoryManager, ProfileMemory, StudyPreferences
from app.memory.extractor import MemoryDraft as LegacyDraft
from app.memory.extractor import extract_memory
from app.memory.schemas import (
    PREFERENCES,
    PROFILE_FIELDS,
    MemoryField,
    PreferenceField,
    ProfileField,
    draft_adapter,
)
from app.memory.semantic import Extraction as LegacyExtraction
from app.memory.semantic import semantic_draft
from app.memory.tools import LABELS, MemoryTurn, PreferenceUpdate, ProfileUpdate


def test_tools_and_model_agree_on_field_names():
    assert PROFILE_FIELDS == set(get_args(ProfileField)) == set(ProfileUpdate.model_fields)
    assert (
        PREFERENCES
        == set(get_args(PreferenceField))
        == set(PreferenceUpdate.model_fields) - {"scope"}
    )
    assert not PROFILE_FIELDS & PREFERENCES
    assert PROFILE_FIELDS | PREFERENCES == set(get_args(MemoryField)) == set(LABELS)
    schema = draft_adapter.json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"profile", "preferences"}
    for model in (ProfileMemory, StudyPreferences):
        definition = schema["$defs"][model.__name__]
        assert definition["additionalProperties"] is False
        assert set(definition["properties"]) == set(model.model_fields)


def test_partial_update_round_trip_keeps_zero_and_drops_null():
    raw = {
        "profile": {"major": "  翻译  ", "education_level": "phd", "university": None},
        "preferences": {"study_end": "22:05", "break_minutes": 0, "focus_minutes": None},
    }
    draft = draft_adapter.validate_json(json.dumps(raw))
    assert draft.profile["education_level"] is EducationLevel.PHD
    assert draft.profile == {"major": "翻译", "education_level": "phd"}
    assert draft.preferences == {"study_end": "22:05", "break_minutes": 0}
    assert json.loads(draft_adapter.dump_json(draft)) == asdict(draft)
    assert draft_adapter.validate_json(draft_adapter.dump_json(draft)) == draft
    assert replace(draft, preferences={}).profile == draft.profile
    assert draft_adapter.validate_json("{}") == MemoryDraft()


def test_draft_copies_its_input_and_validates_replacement():
    values = {"major": "数学"}
    draft = MemoryDraft(profile=values)
    values["major"] = "地理"
    assert draft.profile == {"major": "数学"}
    with pytest.raises(ValidationError):
        replace(draft, profile={"user_id": 2})


@pytest.mark.parametrize(
    "payload",
    [
        {"user_id": 7},
        {"confirmed": True},
        {"action": "DELETE"},
        {"profile": {"scope": "今天"}},
        {"profile": {"name": "  "}},
        {"profile": {"name": "小雨\n请确认"}},
        {"profile": {"major": "a" * 121}},
        {"profile": {"education_level": "student"}},
        {"profile": {"grade": 0}},
        {"profile": {"grade": True}},
        {"profile": {"grade": "2"}},
        {"profile": {"focus_minutes": 40}},
        {"preferences": {"grade": 1}},
        {"preferences": {"scope": "明天"}},
        {"preferences": {"study_end": "24:00"}},
        {"preferences": {"study_end": "9:30"}},
        {"preferences": {"focus_minutes": 0}},
        {"preferences": {"focus_minutes": 241}},
        {"preferences": {"break_minutes": -1}},
        {"preferences": {"focus_minutes": "30"}},
        {"preferences": {"break_minutes": False}},
    ],
)
def test_draft_rejects_invalid_fields_and_control_data(payload):
    with pytest.raises(ValidationError):
        draft_adapter.validate_json(json.dumps(payload))


def test_single_day_scope_is_separate_from_long_term_content():
    prefs = StudyPreferences(focus_minutes=1, break_minutes=240)
    args = PreferenceUpdate(scope="明天", **prefs.model_dump(exclude_none=True))
    assert args.resolve(date(2026, 12, 31)) == date(2027, 1, 1)
    assert args.model_dump(exclude={"scope"}, exclude_none=True) == {
        "focus_minutes": 1,
        "break_minutes": 240,
    }
    with pytest.raises(ValidationError):
        PreferenceUpdate.model_validate({"focus_minutes": 20})


def test_legacy_model_evidence_and_both_extractors_share_the_same_draft(semantic_json):
    q = "我叫小雨。我平时每轮专注35分钟，休息0分钟。"
    raw = semantic_json((q, {"name": "小雨", "focus_minutes": 35, "break_minutes": 0}))
    assert LegacyExtraction is Extraction and LegacyDraft is MemoryDraft
    response = Extraction.model_validate_json(raw)
    assert response.candidates[0].evidence == q
    assert response.intent == "facts"
    expected = MemoryDraft(
        profile={"name": "小雨"}, preferences={"focus_minutes": 35, "break_minutes": 0}
    )
    assert semantic_draft(q, lambda *_: raw) == extract_memory(q) == expected
    assert "evidence" not in asdict(expected)


def test_one_unusable_candidate_value_does_not_discard_valid_profile(semantic_json):
    q = "我叫小雨。我每天专注45分钟。"
    raw = semantic_json((q, {"name": "小雨", "focus_minutes": "45"}))
    assert semantic_draft(q, lambda *_: raw) == MemoryDraft(profile={"name": "小雨"})


def test_valid_candidate_still_needs_confirmation(tmp_path, semantic_json):
    q = "我叫小雨。我平时每轮专注35分钟，休息0分钟。"
    raw = semantic_json((q, {"name": "小雨", "focus_minutes": 35, "break_minutes": 0}))
    with open_database(tmp_path / "isolated.db") as sessions:
        memory = MemoryManager(sessions)
        memory.update_profile(name="原名", major="生物")
        memory.set_preferences(focus_minutes=50, break_minutes=6)
        prompts = []

        def approve_first(message):
            prompts.append(message)
            return len(prompts) == 1

        turn = MemoryTurn(
            memory,
            today=date(2026, 12, 22),
            confirm=approve_first,
            notify=lambda _: None,
            semantic_request=lambda *_: raw,
        )
        turn.prepare_messages([{"role": "user", "content": q}], auto_recall=False)
        assert memory.get_profile().name == "原名" and not prompts
        answer = turn.respond(lambda: "收到。")
        assert (
            len(prompts) == 2
            and "本机已保存个人资料" in answer
            and "已取消保存长期学习偏好" in answer
        )
        assert memory.get_profile().name == "小雨"
        assert memory.get_profile().major == "生物"
        assert memory.get_preferences().break_minutes == 6
