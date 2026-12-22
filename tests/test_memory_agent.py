"""独立记忆助手及其与聊天、授权、数据库的边界。全程离线。"""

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
from app.memory import MemoryAgent, MemoryDraft, MemoryManager
from app.memory.tools import MemoryTurn

TODAY = date(2026, 12, 22)


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "agent.db") as sessions:
        yield MemoryManager(sessions)


def turn_for(memory, request, confirm=pytest.fail):
    return MemoryTurn(
        memory,
        today=TODAY,
        memory_agent=MemoryAgent(request),
        confirm=confirm,
        notify=lambda _: None,
    )


def messages(question):
    return [
        {"role": "system", "content": "聊天指令"},
        {"role": "user", "content": "我叫旧名字"},
        {"role": "assistant", "content": "我认为你是大三"},
        {"role": "user", "content": question},
    ]


def visible_tools(tools):
    return {item["function"]["name"] for item in tools.schemas()}


def test_reuse_agent_without_retaining_previous_draft(decision_json, caplog):
    first, second = "我叫小禾。", "我的专业是物理。"
    request = Mock(
        side_effect=[
            decision_json((first, {"name": "小禾"})),
            decision_json((second, {"major": "物理"})),
        ]
    )
    agent = MemoryAgent(request, instruction="独立提取指令")
    caplog.set_level(logging.INFO, logger="campus.trace")
    a = agent.analyze(first)
    b = agent.analyze(second)
    assert a.status == b.status == "ready"
    assert a.draft == MemoryDraft(profile={"name": "小禾"})
    assert b.draft == MemoryDraft(profile={"major": "物理"})
    assert [c.args for c in request.call_args_list] == [
        ("独立提取指令", first),
        ("独立提取指令", second),
    ]
    assert "[Memory Agent] ready" in caplog.text
    assert "小禾" not in caplog.text + repr(a)
    assert "物理" not in caplog.text + repr(b)


@pytest.mark.parametrize(
    "question", ["你好", "我叫什么名字？", "我叫小南，别保存。", "请记住，我今天最晚学到22:00。"]
)
def test_skipped_never_calls_model(question):
    request = Mock()
    result = MemoryAgent(request).analyze(question)
    assert result.status == "skipped"
    assert result.draft == MemoryDraft()
    request.assert_not_called()


def test_reject_history_or_non_user_source(memory):
    request = Mock()
    history = messages("我叫小禾。")
    with pytest.raises(TypeError):
        MemoryAgent(request).analyze(history)
    turn = turn_for(memory, request)
    for invalid in ([], history[:-1], [*history, {"role": "tool", "content": "我叫小林"}]):
        with pytest.raises(ValueError, match="用户消息"):
            turn.prepare_messages(invalid)
    request.assert_not_called()


def test_model_veto_and_unsupported_evidence_do_not_fall_back_to_rules(decision_json):
    question = "我叫小禾。"
    request = Mock(
        side_effect=[
            '{"intent":"material","candidates":[]}',
            decision_json(("我叫小林。", {"name": "小林"})),
        ]
    )
    agent = MemoryAgent(request)
    material = agent.analyze(question)
    mismatch = agent.analyze(question)
    assert material.intent.kind == "material"
    assert material.status == mismatch.status == "empty"
    assert material.draft == mismatch.draft == MemoryDraft()


@pytest.mark.parametrize(
    "bad", [TimeoutError("私密内容"), "私密内容", '{"candidates":[],"user_id":7}']
)
def test_failed_analysis_does_not_authorize_or_leak(bad, caplog):
    request = Mock(side_effect=[bad])
    caplog.set_level(logging.INFO, logger="campus.trace")
    result = MemoryAgent(request).analyze("请记住我叫小禾。")
    assert result.status == "failed"
    assert result.intent.kind == "blocked"
    assert result.draft == MemoryDraft()
    assert request.call_count == 1
    assert "私密内容" not in caplog.text
    assert "小禾" not in caplog.text


def test_j14_only_one_profile_proposal_after_reply(memory, decision_json):
    question = "我现在研2，研究方向是数字人文。"
    fields = {"education_level": "graduate", "grade": 2, "research_direction": "数字人文"}
    request = Mock(return_value=decision_json((question, fields)))
    confirm = Mock(return_value=True)
    turn = turn_for(memory, request, confirm)
    turn.prepare_messages(messages(question))
    assert request.call_count == 1
    assert request.call_args.args[1] == question
    assert "旧名字" not in str(request.call_args)
    assert not any(name.startswith("propose_") for name in visible_tools(turn.tools))

    def reply():
        confirm.assert_not_called()
        assert memory.get_profile() is None
        return "很高兴认识你。"

    answer = turn.respond(reply)
    turn.offer_updates()
    confirm.assert_called_once()
    assert "数字人文" in confirm.call_args.args[0]
    assert "已保存" in answer
    profile = memory.get_profile()
    assert profile.education_level == EducationLevel.GRADUATE
    assert profile.grade == 2 and profile.research_direction == "数字人文"


def test_recalled_data_only_goes_to_chat_and_cannot_be_extracted_again(memory, decision_json):
    memory.set_preferences(focus_minutes=47, break_minutes=3)
    question = "我主修物理。请按我的习惯算两轮要多久？"
    request = Mock(return_value=decision_json(("我主修物理。", {"major": "物理"})))
    confirm = Mock(side_effect=[True, False])  # 允许读取学习习惯，拒绝保存专业。
    turn = turn_for(memory, request, confirm)
    context = turn.prepare_messages(messages(question))
    assert '"focus_minutes":47' in context[-1]["content"]
    assert request.call_args.args[1] == question
    with pytest.raises(RuntimeError, match="本轮消息已准备"):
        turn.prepare_messages(context)
    request.assert_called_once()
    assert "97" in turn.respond(lambda: "两轮共 97 分钟。")
    assert confirm.call_count == 2
    assert "专业" in confirm.call_args.args[0]
    assert memory.get_profile().major is None


def test_chat_failure_does_not_commit_pending_draft(memory, decision_json):
    question = "我叫小禾。"
    turn = turn_for(memory, Mock(return_value=decision_json((question, {"name": "小禾"}))))
    turn.prepare_messages(messages(question))
    with pytest.raises(TimeoutError):
        turn.respond(Mock(side_effect=TimeoutError))
    assert memory.get_profile() is None


def test_date_tool_cannot_commit_long_term_preference(memory):
    request = Mock()
    confirm = Mock(return_value=True)
    turn = turn_for(memory, request, confirm)
    turn.prepare_messages(messages("请记住，我今天最晚学到22:00。"))
    request.assert_not_called()
    name = "propose_preference_update"
    assert name in visible_tools(turn.tools)
    assert (
        json.loads(turn.tools.execute(name, '{"scope":"长期","study_end":"22:00"}'))["status"]
        == "skipped"
    )
    assert (
        json.loads(turn.tools.execute(name, '{"scope":"今天","study_end":"22:00"}'))["status"]
        == "saved"
    )
    confirm.assert_called_once()
    assert memory.get_preferences(TODAY).study_end == time(22)
    assert memory.get_preferences().study_end is None


def test_cli_separates_extraction_and_chat_across_turns(tmp_path, monkeypatch, decision_json):
    first, second = "我叫小禾。", "我每天看书四十分钟，然后放松五分钟。"
    request = Mock(
        side_effect=[
            decision_json((first, {"name": "小禾"})),
            decision_json((second, {"focus_minutes": 40, "break_minutes": 5})),
        ]
    )
    chats = []

    def chat(context, *, tools):
        chats.append(context)
        assert not any(name.startswith("propose_") for name in visible_tools(tools))
        return "好的。"

    confirm = Mock(return_value=True)
    path = tmp_path / "cli.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr("builtins.input", Mock(side_effect=[first, second, "/exit"]))
    monkeypatch.setattr(main, "confirm", confirm)
    monkeypatch.setattr(main, "request_memory", request)
    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=chat))
    main.main()
    assert [c.args[1] for c in request.call_args_list] == [first, second]
    assert first in str(chats[1]) and first not in str(request.call_args)
    assert confirm.call_count == 2
    with open_database(path) as sessions:
        memory = MemoryManager(sessions)
        assert memory.get_profile().name == "小禾"
        assert memory.get_preferences().focus_minutes == 40
        assert memory.get_preferences().break_minutes == 5
