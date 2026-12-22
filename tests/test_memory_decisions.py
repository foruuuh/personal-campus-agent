"""6.6.3 用模拟模型和独立 SQLite 检查逐字段提议及授权边界。"""

import json
import logging
import sys
from datetime import date, time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import main
from app.db.database import open_database
from app.db.models import EducationLevel
from app.memory import FieldDecision, MemoryAgent, MemoryDraft, MemoryManager
from app.memory.decisions import resolve_decision
from app.memory.tools import MemoryTurn

TODAY = date(2026, 12, 22)
REPLACE = {"missing": "ADD", "different": "UPDATE"}
CLARIFY = {"missing": "ADD", "different": "ASK"}
IGNORE = {"missing": "IGNORE", "different": "IGNORE"}
ASK = {"missing": "ASK", "different": "ASK"}


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "decisions.db") as sessions:
        yield MemoryManager(sessions, user_id=11)


def prepare(memory, text, raw, confirm=pytest.fail):
    model = Mock(return_value=raw)
    turn = MemoryTurn(
        memory, today=TODAY, memory_agent=MemoryAgent(model), confirm=confirm, notify=lambda _: None
    )
    turn.prepare_messages(
        [
            {"role": "system", "content": "聊天系统"},
            {"role": "assistant", "content": "我猜你的专业是天文学。"},
            {"role": "user", "content": text},
        ]
    )
    model.assert_called_once()
    assert model.call_args.args[1] == text
    assert "天文学" not in str(model.call_args)
    return turn


@pytest.mark.parametrize(
    "key,old,new,action",
    [
        ("name", "我", "小雨", "ADD"),
        ("grade", None, 3, "ADD"),
        ("break_minutes", 0, 5, "UPDATE"),
        ("study_end", time(21, 5), "21:05", "IGNORE"),
        ("education_level", EducationLevel.PHD, "graduate", "IGNORE"),
        ("education_level", EducationLevel.GRADUATE, "master", "UPDATE"),
    ],
)
def test_resolve_field(key, old, new, action):
    choice = resolve_decision(key, new, old, FieldDecision(**REPLACE))
    assert choice.action == action


@pytest.mark.parametrize("old,expected", [(None, "ADD"), ("数学", "IGNORE"), ("历史", "ASK")])
def test_same_model_response_private_local_branch(memory, decision_json, old, expected, caplog):
    text = "我的专业是数学。"
    raw = decision_json((text, {"major": "数学"}), decisions={"major": CLARIFY})
    if old:
        memory.update_profile(major=old)
    confirm = Mock(return_value=True)
    caplog.set_level(logging.INFO, logger="campus.trace")
    turn = prepare(memory, text, raw, confirm)
    answer = turn.respond(lambda: "你好。")
    turn.offer_updates()
    assert turn.memory_actions == {"major": expected}
    assert confirm.call_count == int(expected == "ADD")
    assert memory.get_profile().major == (old or "数学")
    assert ("？" in answer) == (expected == "ASK")
    assert ("无变化" in answer) == (expected == "IGNORE")
    assert "历史" not in answer
    assert f"[Memory Decision] {expected} · major" in caplog.text
    assert "历史" not in caplog.text and "数学" not in caplog.text


def test_four_actions_in_one_turn_and_no_old_values_in_model(memory, decision_json):
    memory.update_profile(major="生物工程")
    memory.set_preferences(focus_minutes=55, break_minutes=10)
    text = "我叫小雨。我的专业是数学。我平时每轮专注45分钟，休息5分钟。"
    raw = decision_json(
        ("我叫小雨", {"name": "小雨"}),
        ("我的专业是数学", {"major": "数学"}),
        ("我平时每轮专注45分钟，休息5分钟", {"focus_minutes": 45, "break_minutes": 5}),
        decisions={
            "name": REPLACE,
            "major": REPLACE,
            "focus_minutes": IGNORE,
            "break_minutes": CLARIFY,
        },
    )
    model = Mock(return_value=raw)
    confirm = Mock(return_value=True)
    turn = MemoryTurn(
        memory, today=TODAY, memory_agent=MemoryAgent(model), confirm=confirm, notify=lambda _: None
    )
    context = turn.prepare_messages([{"role": "user", "content": text}])
    assert context == [{"role": "user", "content": text}]
    assert "生物工程" not in str(model.call_args)
    confirm.assert_not_called()
    answer = turn.respond(lambda: "收到。")
    model.assert_called_once()
    confirm.assert_called_once()
    assert "生物工程" in confirm.call_args.args[0]
    assert "生物工程" not in answer
    assert "休息分钟数" in answer and "专注分钟数" not in answer
    assert answer.count("？") == 1
    assert turn.memory_actions == {
        "name": "ADD",
        "major": "UPDATE",
        "focus_minutes": "IGNORE",
        "break_minutes": "ASK",
    }
    assert memory.get_profile().name == "小雨"
    assert memory.get_profile().major == "数学"
    assert memory.get_preferences().focus_minutes == 55
    assert memory.get_preferences().break_minutes == 10


def test_ask_followed_by_explicit_correction_needs_real_confirmation(memory, decision_json):
    memory.update_profile(research_direction="通信原理")
    field = {"research_direction": "计算机视觉"}
    question = "我的研究方向是计算机视觉。"
    raw = decision_json((question, field), decisions={"research_direction": CLARIFY})
    turn = prepare(memory, question, raw)
    assert (
        json.loads(turn.tools.execute("propose_profile_update", json.dumps(field)))["status"]
        == "skipped"
    )
    answer = turn.respond(lambda: "好的。")
    assert answer.count("？") == 1 and "已保存" not in answer
    assert memory.get_profile().research_direction == "通信原理"
    correction = "请把我的研究方向改成计算机视觉。"
    for accepted in (False, True):
        confirm = Mock(return_value=accepted)
        next_turn = prepare(memory, correction, decision_json((correction, field)), confirm)
        reply = next_turn.respond(lambda: "收到。")
        confirm.assert_called_once()
        assert "原值" in confirm.call_args.args[0]
        assert ("已保存" in reply) == accepted
        assert memory.get_profile().research_direction == ("计算机视觉" if accepted else "通信原理")


def test_ask_tentative_has_no_write_candidate_or_automatic_yes(memory, decision_json):
    q = "我的专业是数学。"
    payload = json.loads(decision_json((q, {"major": "数学"}), decisions={"major": ASK}))
    payload["candidates"][0].update(certainty="tentative", should_save=False)
    raw = json.dumps(payload)
    analysis = MemoryAgent(lambda *_: raw).analyze(q)
    assert analysis.draft == MemoryDraft() and analysis.review_only == {"major": "数学"}
    turn = prepare(memory, q, raw)
    assert "专业" in turn.respond(lambda: "明白。")
    assert memory.get_profile() is None
    memory.update_profile(major="数学")
    again = prepare(memory, q, raw)
    assert "？" not in again.respond(lambda: "好的。")
    assert again.memory_actions == {"major": "IGNORE"}
    model = Mock()
    assert MemoryAgent(model).analyze("确认").status == "skipped"
    model.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"subject": "other"},
        {"duration": "temporary"},
        {"evidence": "我主修天文。"},
        {"values": {"major": "生物"}},
        {"certainty": "tentative", "should_save": False},
    ],
)
def test_decision_cannot_bypass_evidence(memory, decision_json, change):
    q = "我的专业是数学。"
    data = json.loads(decision_json((q, {"major": "数学"})))
    data["candidates"][0].update(change)
    turn = prepare(memory, q, json.dumps(data))
    assert turn.respond(lambda: "收到。") == "收到。"
    assert not turn.memory_actions and memory.get_profile() is None


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"name": REPLACE},
        {"major": {"missing": "UPDATE", "different": "ASK"}},
        {"major": {"missing": "ADD", "different": "DELETE"}},
        {"major": {**REPLACE, "confirmed": True}},
        {"major": {**REPLACE, "value": "生物"}},
    ],
)
def test_malformed_or_unbound_decision_fails_closed(memory, semantic_json, bad):
    q = "我的专业是数学。"
    data = json.loads(semantic_json((q, {"major": "数学"})))
    if bad is not None:
        data["decisions"] = bad
    raw = json.dumps(data)
    assert MemoryAgent(lambda *_: raw).analyze(q).status == "failed"
    turn = prepare(memory, q, raw)
    assert turn.respond(lambda: "可以继续聊天。") == "可以继续聊天。"
    assert memory.get_profile() is None


def test_mixed_task_keeps_answer_and_asks_once(memory, decision_json):
    fact = "我平时专注35分钟，休息5分钟。"
    q = fact + "帮我算两轮共多久？"
    raw = decision_json(
        (fact, {"focus_minutes": 35, "break_minutes": 5}),
        decisions={"focus_minutes": ASK, "break_minutes": ASK},
    )
    turn = prepare(memory, q, raw)
    answer = turn.respond(lambda: "两轮共 75 分钟。")
    assert "75 分钟" in answer and answer.count("？") == 1
    assert "专注分钟数" in answer and "休息分钟数" in answer
    assert memory.get_preferences().focus_minutes is None


def test_refused_write_suppresses_followup_question(memory, decision_json):
    q = "我叫小雨。我的专业是数学。"
    raw = decision_json(
        (q, {"name": "小雨", "major": "数学"}), decisions={"name": REPLACE, "major": ASK}
    )
    turn = prepare(memory, q, raw, lambda _: False)
    result = turn.respond(lambda: "好的。")
    assert "已取消" in result and "？" not in result
    assert memory.get_profile() is None


@pytest.mark.parametrize("should_save", [True, False])
def test_ignore_does_not_read_or_write_database(decision_json, should_save):
    text = "我叫小雨。"
    payload = json.loads(decision_json((text, {"name": "小雨"}), decisions={"name": IGNORE}))
    payload["candidates"][0]["should_save"] = should_save
    turn = prepare(MemoryManager(), text, json.dumps(payload))
    assert turn.respond(lambda: "你好。") == "你好。"
    assert turn.memory_actions == {"name": "IGNORE"}


def test_no_implicit_degree_without_its_own_decision(memory, decision_json):
    q = "我是大二学生。"
    turn = prepare(memory, q, decision_json((q, {"grade": 2})), lambda _: True)
    turn.respond(lambda: "你好。")
    profile = memory.get_profile()
    assert profile.grade == 2 and profile.education_level is None
    assert turn.memory_actions == {"grade": "ADD"}


def test_cli_decisions_ask_then_correct_without_leaking_old_values(
    tmp_path, monkeypatch, capsys, caplog, decision_json
):
    path = tmp_path / "cli.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    monkeypatch.setattr(sys, "argv", ["main.py", "--trace"])
    caplog.set_level(logging.INFO, logger="campus.trace")
    intro = "我的研究方向是通信原理。"
    fact = "我的研究方向是计算机视觉。"
    update = "请把我的研究方向改成计算机视觉。"
    field = "research_direction"
    original = decision_json((intro, {field: "通信原理"}), decisions={field: CLARIFY})
    model = Mock(
        side_effect=[
            original,
            original,
            decision_json((fact, {field: "计算机视觉"}), decisions={field: CLARIFY}),
            decision_json((update, {field: "计算机视觉"})),
        ]
    )
    monkeypatch.setattr(main, "request_memory", model)
    lines = iter([intro, "确认", intro, "/clear", fact, update, "确认", "/exit"])
    prompts = []

    def read(prompt):
        if "输入“确认”" in prompt:
            prompts.append(prompt)
        return next(lines)

    def reply(context, *, tools):
        if context[-1]["content"] in (fact, update):
            assert "通信原理" not in str(context)
        return "收到。"

    monkeypatch.setattr("builtins.input", read)
    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=reply))
    main.main()
    output = capsys.readouterr().out
    assert output.count("已保存个人资料") == 2 and output.count("？") == 1
    assert len(prompts) == 2 and "原值" in prompts[1] and "通信原理" in prompts[1]
    assert [call.args[1] for call in model.call_args_list] == [intro, intro, fact, update]
    assert "通信原理" not in str(model.call_args)
    assert "通信原理" not in caplog.text and "计算机视觉" not in caplog.text
    assert [
        line.split()[2] for line in caplog.messages if line.startswith("[Memory Decision]")
    ] == ["ADD", "IGNORE", "ASK", "UPDATE"]
    with open_database(path) as sessions:
        assert MemoryManager(sessions).get_profile().research_direction == "计算机视觉"
