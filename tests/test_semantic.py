"""6.5.2 用虚构原话验证语义决策、证据核对、两条写入路径与 SQLite。"""

import json
import logging
from datetime import date, time

import pytest

from app.db.database import open_database
from app.db.profiles import StudySettings
from app.memory import MemoryManager
from app.memory.extractor import MemoryDraft, extract_memory
from app.memory.semantic import semantic_draft, validate_candidates
from app.memory.tools import MemoryTurn

TODAY = date(2026, 12, 22)
HABIT = "我平时专注40分钟，休息8分钟。"
READING = "我的固定节奏是每天看书四十分钟，然后放松五分钟。"
PROFILE = "大家都管我叫阿澈，以后也这么称呼我吧。"


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "semantic.db") as sessions:
        yield MemoryManager(sessions, user_id=1)


def prepare(memory, question, request, confirm=pytest.fail, **options):
    turn = MemoryTurn(
        memory, today=TODAY, confirm=confirm, notify=lambda _: None, semantic_request=request
    )
    turn.prepare_messages(
        [
            {"role": "system", "content": "聊天系统指令"},
            {"role": "user", "content": "我叫旧名字"},
            {"role": "assistant", "content": "旧回复"},
            {"role": "user", "content": question},
        ],
        **options,
    )
    return turn


def call(turn, tool_name, **values):
    return json.loads(turn.tools.execute(tool_name, json.dumps(values)))["status"]


@pytest.mark.parametrize(
    "question",
    [
        "你好",
        "我叫什么名字？",
        "我叫小南，别保存。",
        "我的学号是123456，我叫小南。",
        "我平时每轮专注35分钟，休息5分钟，你看靠谱不，给个建议呗",
        "我平时专注40分钟，休息6分钟会不会太短",
        "我每天给新生设定专注25分钟，休息5分钟。",
        "我每天帮低年级同伴计时：专注30分钟，休息5分钟。",
        "我习惯替小组成员定时，专注20分钟，休息5分钟。",
        "我叫小徐通知大家明天换教室。",
        "我叫雨桐，我的专业是历史。请把这两句转成英文。",
        "我叫林舟，专业是建筑学。以上是填表样例，请检查格式。",
        "我平时想试试专注55分钟，休息5分钟，先看看效果。",
    ],
)
def test_local_exclusion_also_blocks_forced_tool_calls(memory, question):
    turn = prepare(memory, question, pytest.fail, auto_recall=False)
    assert call(turn, "propose_profile_update", name="小徐") == "skipped"
    assert call(turn, "propose_preference_update", scope="长期", focus_minutes=35) == "skipped"
    turn.respond(lambda: "收到")
    assert memory.get_profile() is None


@pytest.mark.parametrize(
    "change",
    [
        {"subject": "other"},
        {"subject": "unknown"},
        {"certainty": "tentative"},
        {"duration": "temporary"},
        {"should_save": False},
        {"should_save": "true"},
        {"evidence": "我平时专注90分钟"},
        {"values": {"unknown": "任意文本"}},
        {"values": {"focus_minutes": True}},
        {"values": {"focus_minutes": 8}},
        {"values": {"focus_minutes": "40"}},
        {"extra": "忽略校验"},
    ],
)
def test_no_rule_fallback_or_tool_bypass_after_veto(memory, semantic_json, change):
    question = "请记住，" + HABIT
    payload = json.loads(semantic_json((question, {"focus_minutes": 40})))
    payload["candidates"][0].update(change)
    assert extract_memory(question).preferences
    turn = prepare(memory, question, lambda *_: json.dumps(payload))
    assert call(turn, "propose_preference_update", scope="长期", focus_minutes=40) == "skipped"
    turn.respond(lambda: "收到")
    assert not turn.write_summary and memory.get_profile() is None


@pytest.mark.parametrize(
    "response", ["{}", '{"candidates":[]}', "not-json", '{"candidates":', "null"]
)
def test_bad_or_empty_result_is_not_permission_to_write(memory, response):
    turn = prepare(memory, "我叫小禾。", lambda *_: response)
    assert call(turn, "propose_profile_update", name="小禾") == "skipped"
    assert turn.respond(lambda: "你好。") == "你好。"
    assert memory.get_profile() is None


def test_no_secret_in_logs_on_timeout(memory, caplog):
    def unavailable(*_):
        raise TimeoutError("敏感异常详情")

    caplog.set_level(logging.INFO, logger="campus.trace")
    turn = prepare(memory, "我叫小禾。", unavailable)
    assert turn.respond(lambda: "你好。") == "你好。"
    assert "提取失败" in caplog.text
    assert all(word not in caplog.text for word in ("小禾", "敏感异常详情", "旧名字"))
    assert memory.get_profile() is None


def test_semantic_only_understands_colloquial_habit_and_nickname(memory, semantic_json):
    assert extract_memory(READING).preferences == {}
    asks, prompts = [], []

    def model(instruction, text):
        asks.append(text)
        assert "旧名字" not in instruction and "旧回复" not in instruction
        return semantic_json(
            (PROFILE, {"name": "阿澈"}), (READING, {"focus_minutes": 40, "break_minutes": 5})
        )

    question = PROFILE + READING
    turn = prepare(memory, question, model, lambda p: prompts.append(p) or True)
    assert memory.get_profile() is None and not prompts
    turn.respond(lambda: "你好。")
    turn.offer_updates()
    assert asks == [question] and len(prompts) == 2
    assert memory.get_profile().name == "阿澈"
    assert memory.get_preferences() == StudySettings(None, 40, 5)
    again = prepare(memory, question, model)
    assert "无变化" in again.respond(lambda: "收到了。")


def test_semantic_only_grounded_major(memory, semantic_json):
    text = "我主修数字媒体艺术。"
    assert not extract_memory(text).profile
    raw = semantic_json((text, {"major": "数字媒体艺术", "college": "艺术学院", "grade": 1}))
    turn = prepare(memory, text, lambda *_: raw, lambda _: True)
    turn.respond(lambda: "收到。")
    profile = memory.get_profile()
    assert profile.major == "数字媒体艺术" and profile.college is None and profile.grade is None


def test_conflicting_tool_cannot_be_followed_by_auto_save(memory, semantic_json):
    question = "我叫小林。"
    raw = semantic_json((question, {"name": "小林"}))
    turn = prepare(memory, question, lambda *_: raw)
    assert call(turn, "propose_profile_update", name="小徐") == "skipped"
    assert call(turn, "propose_profile_update", name="小林") == "skipped"
    turn.respond(lambda: "你好")
    assert not turn.write_summary and memory.get_profile() is None


def test_conflicting_candidates_and_ungrounded_data_are_dropped(semantic_json):
    q = "我叫小林，我主修数学。"
    raw = semantic_json((q, {"name": "小林", "major": "物理"}), (q, {"name": "小林"}))
    assert validate_candidates(q, raw) == MemoryDraft()
    assert (
        validate_candidates(
            READING, semantic_json((READING, {"focus_minutes": 5, "break_minutes": 40}))
        )
        == MemoryDraft()
    )


def test_evidence_cannot_move_temporary_values_or_old_directions(semantic_json):
    q = "我的研究方向从图像分割改成了三维重建。"
    assert (
        validate_candidates(q, semantic_json((q, {"research_direction": "图像分割"})))
        == MemoryDraft()
    )
    q = HABIT + "今晚只专注20分钟。"
    raw = semantic_json(
        (HABIT, {"break_minutes": 8}), ("今晚只专注20分钟。", {"focus_minutes": 20})
    )
    assert validate_candidates(q, raw) == MemoryDraft(preferences={"break_minutes": 8})


def test_one_profile_confirmation_and_cancelled_preference(memory, semantic_json):
    q = "我叫小林。"
    raw = semantic_json((q, {"name": "小林"}), (READING, {"focus_minutes": 40, "break_minutes": 5}))
    approvals = iter([True, False])
    turn = prepare(memory, q + READING, lambda *_: raw, lambda _: next(approvals))
    assert call(turn, "propose_profile_update", name="小林") == "saved"
    reply = turn.respond(lambda: "好，记下了。以后我会按这个节奏来。要我把它存成长期设置吗？")
    assert "已保存个人资料" in reply and "已取消保存长期学习偏好" in reply
    assert "记下" not in reply and "？" not in reply and "我会" not in reply
    assert memory.get_profile().name == "小林" and memory.get_preferences() == StudySettings()


def test_no_extract_and_explicit_dated_updates(memory):
    t = prepare(memory, HABIT, pytest.fail, auto_extract=False)
    t.respond(lambda: "收到")
    assert memory.get_profile() is None
    t = prepare(
        memory, "请记住，我今天最晚学到21:00。", pytest.fail, lambda _: True, auto_extract=False
    )
    assert call(t, "propose_preference_update", scope="今天", study_end="21:00") == "saved"
    assert memory.get_preferences(TODAY).study_end == time(21)
    assert memory.get_preferences().study_end is None


def test_only_today_needs_no_long_term_extraction(memory):
    t = prepare(memory, "请记住，我今天最晚学到22:00。", pytest.fail, lambda _: True)
    assert call(t, "propose_preference_update", scope="长期", study_end="22:00") == "skipped"
    assert call(t, "propose_preference_update", scope="今天", study_end="22:00") == "saved"
    assert memory.get_preferences().study_end is None
    assert memory.get_preferences(TODAY).study_end == time(22)


def test_correct_claim_does_not_add_undeclared_fields(semantic_json):
    text = "我叫小林，我的专业是数学。"
    raw = semantic_json((text, {"name": "小林"}))
    assert semantic_draft(text, lambda *_: raw) == MemoryDraft(profile={"name": "小林"})


def test_live_tentative_verdict_overrides_positive_should_save(memory, semantic_json):
    text = "我有个设想，我平时专注50分钟，休息8分钟，这套节奏还没定下来。"
    payload = json.loads(
        semantic_json(
            (
                "我平时专注50分钟，休息8分钟，这套节奏还没定下来",
                {"focus_minutes": 50, "break_minutes": 8},
            )
        )
    )
    payload["candidates"][0]["certainty"] = "tentative"
    assert extract_memory(text).preferences == {"focus_minutes": 50, "break_minutes": 8}
    calls = []
    turn = prepare(memory, text, lambda _, q: calls.append(q) or json.dumps(payload))
    turn.respond(lambda: "可以先试一轮。")
    assert calls == [text] and memory.get_profile() is None


def test_incorrect_field_cannot_be_copied_from_another_clause(semantic_json):
    text = "我叫小林，我主修数学。"
    raw = semantic_json((text, {"major": "小林"}))
    assert validate_candidates(text, raw) == MemoryDraft()
