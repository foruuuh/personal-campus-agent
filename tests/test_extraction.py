"""6.5 本地候选、授权、去重和跨进程使用。全程使用临时 SQLite。"""

import json
import logging
import sys
from datetime import date, time, timedelta
from types import SimpleNamespace

import main
import pytest
from app.db.database import open_database
from app.db.models import EducationLevel
from app.db.profiles import StudySettings
from app.memory import MemoryManager
from app.memory.extractor import MemoryDraft, extract_memory
from app.memory.tools import MemoryTurn
from app.tool_calling import run_with_tools
from sqlalchemy.exc import SQLAlchemyError

TODAY = date(2026, 12, 22)
INTRO = "我叫小禾，是示例大学信息学院电子信息专业的硕士二年级学生，研究方向是图像分割。"
HABIT = "我平时每段专注 45 分钟，段间休息 10 分钟，最晚学到晚上十点半。"


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "student.db") as sessions:
        yield MemoryManager(sessions, user_id=7)


def prepare(memory, question, confirm=pytest.fail, *, notify=lambda _: None, **options):
    turn = MemoryTurn(memory, today=TODAY, confirm=confirm, notify=notify)
    turn.prepare_messages(
        [{"role": "system", "content": "系统提示"}, {"role": "user", "content": question}],
        **options,
    )
    return turn


def execute(turn, tool, **kwargs):
    return json.loads(turn.tools.execute(tool, json.dumps(kwargs)).content)


def test_extract_introduction_and_habits_without_save_command():
    draft = extract_memory(INTRO + HABIT)
    assert draft.profile == {
        "name": "小禾",
        "university": "示例大学",
        "college": "信息学院",
        "major": "电子信息",
        "education_level": EducationLevel.MASTER,
        "grade": 2,
        "research_direction": "图像分割",
    }
    assert draft.preferences == {"focus_minutes": 45, "break_minutes": 10, "study_end": "22:30"}
    assert extract_memory("我是一名计算机专业的大二学生，想学 AI。").profile == {
        "major": "计算机",
        "education_level": EducationLevel.UNDERGRADUATE,
        "grade": 2,
    }
    assert extract_memory("我现在研二了。").profile == {
        "education_level": EducationLevel.GRADUATE,
        "grade": 2,
    }


@pytest.mark.parametrize(
    "text",
    [
        "我室友平时每次专注 90 分钟，休息 10 分钟。",
        "如果我是硕士二年级，应该如何准备实习？",
        "我叫小禾，但不要记录。",
        "别保存，我平时每轮学习 40 分钟。",
        "帮我翻译“我叫小禾，我的专业是数学”。",
        "我打算把研究方向改成多模态。",
        "我平时每次专注 45 分钟合适吗？",
        "我今天每段专注 40 分钟，休息 5 分钟。",
        "我平时专注 45 分钟，今晚改成 30 分钟。",
        "我通常一轮专注 500 分钟。",
        "我通常专注45分钟，专注50分钟。",
        "我想了解示例大学。",
        "我的专业是什么？",
        "我叫小禾，我叫小北。",
        "我平时的验证码是123456。",
        "我刚才说了什么？",
        "我一般专注多久，休息几分钟？",
    ],
)
def test_skip_uncertain_or_temporary_facts(text):
    assert extract_memory(text) == MemoryDraft()


@pytest.mark.parametrize(
    "question",
    [
        "我平时专注35分钟，休息5分钟合适吗？请简答。",  # N07
        "我平时专注35分钟休息5分钟合适吗？请简答。",  # S08
        "我平时专注35分钟, 休息5分钟，怎么样",
        "把我的学习偏好改成专注35分钟，休息5分钟可以吗？",
        "我叫小林去图书馆了。请把这句话改得礼貌一些。",  # N10
        "我叫小林去图书馆了。",
        "我叫小林帮忙。",
        "我叫小林。请润色这句话。",
        "我每天提醒弟弟专注25分钟，休息5分钟。",  # S07
        "我每天让小林专注25分钟，休息5分钟。",
        "请记住，我妹妹平时专注35分钟，休息5分钟。",
    ],
)
def test_no_write_even_if_model_proposes_a_substring(memory, question):
    memory.update_profile(name="小禾")
    memory.set_preferences(focus_minutes=45, break_minutes=10)
    assert extract_memory(question) == MemoryDraft()
    turn = prepare(memory, question, auto_recall=False)
    assert execute(turn, "propose_profile_update", name="小林")["status"] == "skipped"
    assert (
        execute(turn, "propose_preference_update", scope="长期", break_minutes=5)["status"]
        == "skipped"
    )
    turn.offer_updates()
    assert memory.get_profile().name == "小禾"
    assert memory.get_preferences() == StudySettings(None, 45, 10)


def test_evidence_for_a_tool_must_come_from_the_statement(memory):
    prompts = []
    turn = prepare(
        memory,
        "请记住，我叫小林。我平时专注35分钟，休息5分钟合适吗？",
        lambda msg: prompts.append(msg) or True,
    )
    assert (
        execute(turn, "propose_preference_update", scope="长期", focus_minutes=35)["status"]
        == "skipped"
    )
    turn.offer_updates()
    assert len(prompts) == 1
    assert memory.get_profile().name == "小林"
    assert memory.get_preferences() == StudySettings()


def test_model_cannot_relabel_a_name_as_a_major(memory):
    turn = prepare(memory, "我叫小林。", lambda _: True)
    assert execute(turn, "propose_profile_update", major="小林")["status"] == "skipped"
    turn.offer_updates()
    assert memory.get_profile().name == "小林" and memory.get_profile().major is None


def test_only_persist_the_stable_sentence(memory):
    turn = prepare(
        memory, "我平时专注50分钟，休息8分钟。今晚只学20分钟，帮我简单安排一下。", lambda _: True
    )
    turn.offer_updates()
    assert memory.get_preferences() == StudySettings(None, 50, 8)
    assert memory.get_stored_preferences(TODAY) == StudySettings()


def test_model_cannot_move_values_between_long_and_today(memory):
    turn = prepare(memory, "我平时专注50分钟，休息8分钟。请记住，今晚最晚学到21:00。")
    for scope, values in [("今天", {"focus_minutes": 50}), ("长期", {"study_end": "21:00"})]:
        assert (
            execute(turn, "propose_preference_update", scope=scope, **values)["status"] == "skipped"
        )
    assert memory.get_profile() is None


def test_just_stating_a_habit_never_shares_old_values_with_model(memory):
    memory.set_preferences(focus_minutes=45, break_minutes=10)
    turn = prepare(memory, "我习惯每次专注半小时，休息五分钟。")
    assert not any(schema["function"]["name"].startswith("get_") for schema in turn.tools.schemas())
    result = execute(turn, "get_study_preferences", scope="长期", fields=["focus_minutes"])
    assert result["status"] == "skipped" and "45" not in str(result)


def test_clear_colloquial_facts():
    assert extract_memory("我一直用番茄钟，通常是学25分钟歇5分钟。").preferences == {
        "focus_minutes": 25,
        "break_minutes": 5,
    }
    assert extract_memory("我现在主攻的是自然语言处理，组会刚结束。").profile == {
        "research_direction": "自然语言处理"
    }
    assert extract_memory("我今天学25分钟歇5分钟。") == MemoryDraft()


@pytest.mark.parametrize("word,minutes", [("四十五分钟", 45), ("半小时", 30), ("一个小时", 60)])
def test_spoken_durations(word, minutes):
    draft = extract_memory(f"我通常每轮专注{word}，休息十分钟，最晚学到晚上十一点半。")
    assert draft.preferences == {
        "focus_minutes": minutes,
        "break_minutes": 10,
        "study_end": "23:30",
    }


def test_correction_does_not_reapply_old_value_from_model(memory):
    memory.update_profile(research_direction="图像分割")
    prompts = []
    turn = prepare(
        memory, "我的研究方向从图像分割改成了三维重建。", lambda msg: prompts.append(msg) or True
    )
    result = execute(turn, "propose_profile_update", research_direction="图像分割")
    turn.offer_updates()
    assert result == {"status": "saved"}
    assert len(prompts) == 1 and '研究方向 "三维重建"（原值 "图像分割"）' in prompts[0]
    assert memory.get_profile().research_direction == "三维重建"


def test_cancel_second_preview_keeps_the_confirmed_profile(memory):
    decisions = iter([True, False])
    turn = prepare(memory, INTRO + HABIT, lambda _: next(decisions))
    turn.offer_updates()
    assert memory.get_profile().name == "小禾"
    assert memory.get_preferences() == StudySettings()


def test_only_changed_fields_and_no_loss_of_specific_degree(memory, caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    memory.update_profile(
        name="小禾",
        education_level=EducationLevel.MASTER,
        grade=1,
        major="电子信息",
        research_direction="图像分割",
    )
    prompts = []
    turn = prepare(
        memory,
        "我叫小禾，我现在研二了，我的研究方向改成了三维重建。",
        lambda text: prompts.append(text) or True,
    )
    assert memory.get_profile().grade == 1
    turn.offer_updates()
    turn.offer_updates()
    assert len(prompts) == 1
    assert all(word in prompts[0] for word in ("年级 2", "原值 1", "图像分割", "三维重建"))
    assert all(word not in prompts[0] for word in ("小禾", "学历阶段", "电子信息"))
    profile = memory.get_profile()
    assert profile.grade == 2 and profile.research_direction == "三维重建"
    assert profile.major == "电子信息" and profile.education_level == EducationLevel.MASTER
    assert "自动提取" in caplog.text
    assert all(v not in caplog.text for v in ("小禾", "图像分割", "三维重建"))
    # 下一轮同一事实也不重复确认。
    prepare(memory, "我的研究方向是三维重建。").offer_updates()


def test_preference_update_preserves_zero_and_date_overrides(memory):
    memory.set_preferences(focus_minutes=45, break_minutes=10, study_end=time(21))
    memory.set_preferences(only_on=TODAY, focus_minutes=25)
    prompts = []
    turn = prepare(
        memory, "我通常每轮学习45分钟，中间不休息。", lambda msg: prompts.append(msg) or True
    )
    turn.offer_updates()
    assert len(prompts) == 1 and "休息分钟数 0" in prompts[0] and "原值 10" in prompts[0]
    assert "专注分钟数" not in prompts[0]
    assert memory.get_preferences() == StudySettings(time(21), 45, 0)
    assert memory.get_preferences(TODAY) == StudySettings(time(21), 25, 0)
    assert memory.get_preferences(TODAY + timedelta(days=1)) == memory.get_preferences()
    prepare(memory, "我通常每轮学习45分钟，中间不休息。").offer_updates()


def test_denial_does_not_create_user_or_reprompt(memory):
    prompts = []
    turn = prepare(memory, INTRO + HABIT, lambda text: prompts.append(text) or False)
    turn.offer_updates()
    turn.offer_updates()
    assert len(prompts) == 1
    assert memory.get_profile() is None and memory.get_preferences() == StudySettings()


def test_tool_and_fallback_share_the_same_proposal(memory):
    prompts = []
    turn = prepare(memory, INTRO + HABIT, lambda msg: prompts.append(msg) or True)
    assert execute(turn, "propose_profile_update", name="小禾") == {"status": "saved"}
    turn.offer_updates()
    assert len(prompts) == 2
    assert "电子信息" in prompts[0] and "长期" in prompts[1]
    assert memory.get_profile().major == "电子信息"
    assert memory.get_preferences() == StudySettings(time(22, 30), 45, 10)
    same = prepare(memory, INTRO)
    assert execute(same, "propose_profile_update", name="小禾") == {"status": "unchanged"}
    same.offer_updates()


def test_explicit_cancel_stops_automatic_fallback(memory):
    prompts = []
    turn = prepare(memory, "请记住，" + HABIT, lambda msg: prompts.append(msg) or False)
    assert execute(turn, "propose_preference_update", scope="长期", focus_minutes=45) == {
        "status": "cancelled"
    }
    turn.offer_updates()
    assert len(prompts) == 1 and memory.get_profile() is None


def test_refusing_a_read_also_stops_automatic_updates(memory):
    memory.update_profile(major="数学")
    prompts = []
    turn = prepare(
        memory,
        "根据我的专业给我建议。我平时专注45分钟，休息10分钟。",
        lambda msg: prompts.append(msg) or False,
    )
    turn.offer_updates()
    assert len(prompts) == 1 and "将向模型发送" in prompts[0]
    assert memory.get_preferences() == StudySettings()


@pytest.mark.parametrize(
    "text",
    [
        "别保存，我叫小禾。",
        "如果我叫小禾，请记住我的名字。",
        "我室友叫小禾，请记住他每轮专注 45 分钟。",
        "我叫什么名字？",
    ],
)
def test_model_cannot_bypass_local_guard(memory, text):
    turn = prepare(memory, text)
    assert execute(turn, "propose_profile_update", name="小禾")["status"] == "skipped"
    assert (
        execute(turn, "propose_preference_update", scope="长期", focus_minutes=45)["status"]
        == "skipped"
    )
    turn.offer_updates()
    assert memory.get_profile() is None


def test_unmentioned_model_arguments_are_not_saved(memory):
    turn = prepare(memory, "我叫小禾。", lambda _: True)
    assert execute(turn, "propose_profile_update", name="小禾", major="数学")["status"] == "skipped"
    turn.offer_updates()
    assert memory.get_profile().name == "小禾" and memory.get_profile().major is None
    turn = prepare(memory, "请记住我平时专注 45 分钟。")
    assert (
        execute(turn, "propose_preference_update", scope="长期", focus_minutes=45, break_minutes=5)[
            "status"
        ]
        == "skipped"
    )
    assert memory.get_preferences() == StudySettings()


def test_temporary_change_requires_matching_explicit_date(memory):
    memory.set_preferences(study_end=time(21))
    turn = prepare(memory, "请记住，今天我最晚学到 21:00。", lambda _: True)
    for scope in ("长期", "明天"):
        assert (
            execute(turn, "propose_preference_update", scope=scope, study_end="21:00")["status"]
            == "skipped"
        )
    assert execute(turn, "propose_preference_update", scope="今天", study_end="21:00") == {
        "status": "saved"
    }
    memory.set_preferences(study_end=time(20))
    assert memory.get_preferences(TODAY).study_end == time(21)
    assert memory.get_preferences().study_end == time(20)


def test_auto_extract_can_be_disabled_without_breaking_explicit_updates(memory):
    turn = prepare(memory, INTRO + HABIT, auto_extract=False)
    turn.offer_updates()
    assert memory.get_profile() is None
    turn = prepare(memory, "请记住我叫小禾", lambda _: True, auto_extract=False)
    assert execute(turn, "propose_profile_update", name="小禾") == {"status": "saved"}
    assert memory.get_profile().name == "小禾"


def test_failed_update_does_not_silently_claim_success(memory, monkeypatch):
    def fail(**changes):
        raise SQLAlchemyError("敏感错误")

    monkeypatch.setattr(memory, "set_preferences", fail)
    notices = []
    turn = prepare(memory, HABIT, lambda _: True, notify=notices.append)
    turn.offer_updates()
    assert len(notices) == 1 and "失败" in notices[0] and "敏感错误" not in notices[0]
    assert memory.get_profile() is None
    result = turn.finalize_reply("你的学习习惯已经保存。")
    assert "失败" in result and "已经保存" not in result and "敏感错误" not in result


@pytest.mark.parametrize(
    "stale",
    [
        (
            "你保存的长期习惯是每次专注 45 分钟、休息 10 分钟。\n\n"
            "需要我把长期偏好改成专注 30 分钟、休息 5 分钟吗？你确认后我再保存。"
        ),
        "这些还没保存成长期学习偏好，需要的话告诉我，我再帮你记下来。",
        "要我按这个节奏更新吗？",
    ],
)
def test_final_reply_uses_confirmed_preference_and_never_reprompts(memory, stale):
    memory.set_preferences(focus_minutes=45, break_minutes=10)
    prompts = []
    turn = prepare(
        memory, "我习惯每次专注半小时，休息五分钟。", lambda p: prompts.append(p) or True
    )
    turn.offer_updates()
    answer = turn.finalize_reply(stale)
    assert "已保存" in answer and "长期" in answer
    assert all(word not in answer for word in ("？", "确认", "45", "告诉我", "还没"))
    assert len(prompts) == 1 and memory.get_preferences() == StudySettings(None, 30, 5)
    same = prepare(memory, "我平时每轮专注30分钟，休息5分钟。")
    same.offer_updates()
    result = same.finalize_reply("需要我为你记住吗？")
    assert "无变化" in result and "？" not in result


def test_tool_cancel_does_not_invite_another_confirmation(memory):
    memory.update_profile(research_direction="图像分割")
    turn = prepare(memory, "我的研究方向改成了三维重建。", lambda _: False)
    assert execute(turn, "propose_profile_update", research_direction="三维重建") == {
        "status": "cancelled"
    }
    turn.offer_updates()
    result = turn.finalize_reply("你可以在终端确认是否将它存入资料中。")
    assert "取消" in result and "确认" not in result and "图像分割" not in result
    assert memory.get_profile().research_direction == "图像分割"


def test_profile_tool_and_cancelled_preference_have_independent_receipts(memory):
    decisions = iter([True, False])
    turn = prepare(
        memory, "我叫小南，我的专业是化学。我平时专注40分钟，休息5分钟。", lambda _: next(decisions)
    )
    assert execute(turn, "propose_profile_update", name="小南") == {"status": "saved"}
    turn.offer_updates()
    result = turn.finalize_reply("好的，小南。你的学习节奏我也记下了，以后就按这个来。")
    assert "已保存个人资料" in result and "已取消保存长期学习偏好" in result
    assert "记下了" not in result and "以后就按" not in result
    assert memory.get_profile().name == "小南" and memory.get_preferences() == StudySettings()


def test_unknown_tool_after_profile_commit_does_not_retry_or_write_preferences(memory):
    prompts = []
    turn = prepare(
        memory,
        "我叫小南，我的专业是化学。我平时专注40分钟，休息5分钟。",
        lambda msg: prompts.append(msg) or True,
    )
    calls = iter(
        [
            ("propose_profile_update", {"name": "小南", "major": "化学"}),
            ("propose_pref_update", {"scope": "长期", "focus_minutes": 40}),
        ]
    )

    def request(messages, tool_choice):
        name, args = next(calls)
        return {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": name,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        }

    result = turn.respond(lambda: run_with_tools([], request, tools=turn.tools))
    assert "已保存个人资料" in result and "未注册" in result and "偏好未更新" in result
    assert len(prompts) == 1 and memory.get_profile().major == "化学"
    assert memory.get_preferences() == StudySettings()


def test_answer_keeps_unrelated_markdown_and_advice_after_cancellation(memory):
    turn = prepare(memory, "我叫小林。给我一段 Python 示例，说明如何保存文件。", lambda _: False)
    advice = "你可以把代码保存为 main.py。运行后会输出数字。\n\n    print(1); print(2)"
    result = turn.respond(lambda: advice + "\n\n要我保存你的姓名吗？")
    assert advice in result and "已取消保存个人资料" in result and "姓名吗" not in result
    assert memory.get_profile() is None


def test_mixed_task_keeps_answer_and_only_final_receipt_in_history(
    tmp_path, monkeypatch, capsys, decision_json
):
    monkeypatch.setenv("CAMPUS_DB_PATH", str(tmp_path / "turn.db"))
    monkeypatch.setattr(sys, "argv", ["main.py"])
    question = "我平时专注30分钟，休息5分钟。帮我算两轮要多久？"
    extraction = decision_json(
        ("我平时专注30分钟，休息5分钟", {"focus_minutes": 30, "break_minutes": 5})
    )
    monkeypatch.setattr(main, "request_memory", lambda *_: extraction)
    lines = iter([question, "确认", "继续", "/exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(lines))
    requests = []

    def generate(messages, *, tools):
        requests.append(messages)
        if len(requests) == 1:
            return "两轮共 65 分钟，需要我帮你保存这个偏好吗？\n\n还有多少时间可以复习？"
        return "收到。"

    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=generate))
    main.main()
    output = capsys.readouterr().out
    assert len(requests) == 2 and requests[1][1]["content"] == question
    answer = requests[1][2]["content"]
    assert answer in output and "两轮共 65 分钟" in answer and "还有多少时间可以复习？" in answer
    assert "已保存" in answer and "需要我" not in answer and "需要我" not in output
    assert output.count("已保存") == 1


def test_cli_extracts_once_then_reuses_memory_after_restart(
    tmp_path, monkeypatch, capsys, decision_json
):
    path = tmp_path / "campus.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    monkeypatch.setattr(sys, "argv", ["main.py"])
    requests, prompts = [], []
    question = INTRO + HABIT
    extraction = decision_json(
        (INTRO, {"name": "小禾", "major": "电子信息", "research_direction": "图像分割"}),
        (HABIT, {"focus_minutes": 45, "break_minutes": 10, "study_end": "22:30"}),
    )
    monkeypatch.setattr(main, "request_memory", lambda *_: extraction)
    query = "我的研究方向是什么？"
    lines = iter([question, "确认", "确认", "/exit", query, "/exit"])

    def enter(prompt):
        if "输入“确认”" in prompt:
            prompts.append(prompt)
        return next(lines)

    def generate(messages, *, tools):
        requests.append(messages)
        if len(requests) == 1:
            assert messages[-1]["content"] == question
            return "你好。我的研究方向是自然语言处理。"
        assert messages[-1]["content"].endswith(query)
        assert json.loads(messages[-1]["content"].splitlines()[1]) == {
            "profile": {"research_direction": "图像分割"}
        }
        return "你的研究方向是图像分割。"

    monkeypatch.setattr("builtins.input", enter)
    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=generate))
    main.main()
    main.main()
    output = capsys.readouterr().out
    assert len(requests) == 2 and len(prompts) == 2
    assert all("将保存" in prompt for prompt in prompts)
    assert "校园助手：你的研究方向是图像分割。" in output
    assert "小禾" not in str(requests[1])
    with open_database(path) as sessions:
        memory = MemoryManager(sessions, user_id=1)
        assert memory.get_preferences() == StudySettings(time(22, 30), 45, 10)
        assert memory.get_profile().research_direction == "图像分割"
        assert MemoryManager(sessions, user_id=2).get_profile() is None
