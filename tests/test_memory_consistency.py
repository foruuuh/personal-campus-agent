"""6.6.4 的模型响应是测试替身。实际执行授权、SQLite 读写和回复组装。"""

import json
import sys
from datetime import date, time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import SQLAlchemyError

import main
from app.agent import CampusAgent
from app.db.database import open_database
from app.memory import MemoryAgent, MemoryManager, MemoryResult
from app.memory.tools import MemoryTurn

TODAY = date(2026, 12, 22)


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "consistency.db") as sessions:
        yield MemoryManager(sessions)


def response(*entries, intent="facts"):
    """每项是原话、字段、值、不同值时的动作和更正依据。"""
    candidates, decisions = [], {}
    for quote, key, value, action, change in entries:
        candidates.append(
            {
                "subject": "self",
                "certainty": "confirmed",
                "duration": "long_term",
                "should_save": action != "IGNORE",
                "evidence": quote,
                "values": {key: value},
            }
        )
        decisions[key] = {
            "missing": "IGNORE" if action == "IGNORE" else "ADD",
            "different": action,
        }
        if change is not None:
            decisions[key]["change_evidence"] = change
    return json.dumps(dict(intent=intent, candidates=candidates, decisions=decisions))


def prepare(memory, question, raw, confirm=pytest.fail):
    model = Mock(return_value=raw)
    turn = MemoryTurn(
        memory, today=TODAY, memory_agent=MemoryAgent(model), confirm=confirm, notify=lambda _: None
    )
    messages = [{"role": "system", "content": "任务"}, {"role": "user", "content": question}]
    context = turn.prepare_messages(messages)
    model.assert_called_once()
    assert model.call_args.args[1] == question
    assert messages[0]["content"] == "任务"
    return turn, context


@pytest.mark.parametrize(
    "text,key,value,change",
    [
        ("以后统一喊我沐橙，替换原称呼。", "name", "沐橙", "替换原称呼"),
        ("我从原院系转到了密码学院，请按后者登记。", "college", "密码学院", "转到了"),
        ("我的研究方向换成金属疲劳，以这次为准。", "research_direction", "金属疲劳", "以这次为准"),
        ("专业那一格我报错了，麻烦换成康复治疗学。", "major", "康复治疗学", "报错了"),
        ("今后档案里院系这一栏，劳驾换作海事学院。", "college", "海事学院", "换作"),
    ],
)
def test_profile_updates_without_sentence_templates(memory, text, key, value, change):
    memory.update_profile(**{key: "旧资料"})
    confirm = Mock(return_value=True)
    turn, context = prepare(memory, text, response((text, key, value, "UPDATE", change)), confirm)
    assert "旧资料" not in str(context)
    answer = turn.respond(pytest.fail)
    assert isinstance(turn.result, MemoryResult)
    assert turn.memory_actions == {key: "UPDATE"}
    assert answer == turn.result.write_summary and "已保存" in answer and "？" not in answer
    assert "旧资料" not in answer + repr(turn.result)
    assert getattr(memory.get_profile(), key) == value
    turn.offer_updates()
    confirm.assert_called_once()


@pytest.mark.parametrize(
    "text,key,old,value,change",
    [
        ("我的长期专注时长改为51分钟。", "focus_minutes", 40, 51, "改为"),
        ("段间休息那项我决定永久改成零分钟，覆盖旧值。", "break_minutes", 8, 0, "覆盖旧值"),
        ("旧节奏退役，我每轮专注现在固定用三十三分钟。", "focus_minutes", 40, 33, "旧节奏退役"),
        (
            "我长期学习的收工线往前挪，改到晚上八点三十五分。",
            "study_end",
            time(22),
            "20:35",
            "往前挪",
        ),
        ("我的习惯调整了，每晚最迟学到21:50。", "study_end", time(22), "21:50", "调整了"),
    ],
)
def test_preference_updates_keep_numeric_evidence(memory, text, key, old, value, change):
    memory.set_preferences(**{key: old})
    confirm = Mock(return_value=True)
    turn, _ = prepare(memory, text, response((text, key, value, "UPDATE", change)), confirm)
    assert turn.respond(pytest.fail).count("已保存") == 1
    assert turn.memory_actions == {key: "UPDATE"}
    expected = time.fromisoformat(value) if key == "study_end" else value
    assert getattr(memory.get_preferences(), key) == expected
    confirm.assert_called_once()


@pytest.mark.parametrize("change", [None, "", "  ", "换成", "澄江大学"])
def test_bad_change_evidence_only_blocks_overwrite(memory, change):
    q = "我的学校是澄江大学。"
    raw = response((q, "university", "澄江大学", "UPDATE", change))
    new, _ = prepare(memory, q, raw, lambda _: True)
    assert "已保存" in new.respond(pytest.fail)
    same, _ = prepare(memory, q, raw)
    assert "无变化" in same.respond(pytest.fail)
    memory.update_profile(university="梧桐大学")
    conflict, _ = prepare(memory, q, raw)
    answer = conflict.respond(pytest.fail)
    assert conflict.memory_actions == {"university": "ASK"}
    assert conflict.result.pending == ("学校",)
    assert answer.count("？") == 1 and "梧桐大学" not in answer
    assert memory.get_profile().university == "梧桐大学"


def test_change_basis_cannot_be_borrowed_from_another_field(memory):
    memory.update_profile(major="物理", university="旧校")
    first = "请把专业换成光学。"
    second = "我在山海大学读书。"
    raw = response(
        (first, "major", "光学", "UPDATE", "换成"),
        (second, "university", "山海大学", "UPDATE", "换成"),
    )
    confirm = Mock(return_value=True)
    turn, _ = prepare(memory, first + second, raw, confirm)
    answer = turn.respond(pytest.fail)
    assert turn.memory_actions == {"major": "UPDATE", "university": "ASK"}
    assert answer.count("？") == answer.count("已保存") == 1
    assert memory.get_profile().major == "光学" and memory.get_profile().university == "旧校"
    confirm.assert_called_once()
    assert "学校" not in confirm.call_args.args[0]


def test_ignored_field_needs_no_storage_or_question():
    q = "校园活动的花名叫云鹤，略过即可。"
    raw = response((q, "name", "云鹤", "IGNORE", None))
    turn, _ = prepare(MemoryManager(), q, raw)
    answer = turn.respond(pytest.fail)
    assert turn.memory_actions == {"name": "IGNORE"}
    assert answer == "收到。" and turn.result == MemoryResult()


@pytest.mark.parametrize(
    "text,key,value",
    [
        ("我固定每段读三十三分钟。", "focus_minutes", 30),
        ("我平时每段读五小时。", "focus_minutes", 300),
        ("我固定每段专注45分钟，休息8分钟。", "break_minutes", 45),
        ("我每天复习到22:10。", "study_end", "22:15"),
        ("我平常休息半分钟。", "break_minutes", 0),
        ("大家平时都喊我江屿。", "name", "姜雨"),
    ],
)
def test_invalid_values_cannot_enter_approval(memory, text, key, value):
    turn, _ = prepare(memory, text, response((text, key, value, "ASK", None)))
    turn.respond(lambda: "好的。")
    assert turn.result == MemoryResult() and not turn.memory_actions
    assert memory.get_profile() is None


@pytest.mark.parametrize(
    "text", ["改成小禾，别记录。", "我的密码是虚构口令。", "不要更新我的资料。"]
)
def test_privacy_veto_precedes_model(text):
    assert MemoryAgent(pytest.fail).analyze(text).status == "skipped"


@pytest.mark.parametrize("approved", [True, False])
def test_mixed_answer_cannot_veto_or_declare_a_write(memory, approved):
    memory.update_profile(major="历史")
    first = "请把我的专业改成文博。"
    q = first + "帮我计算两轮合计多久？每轮专注30分钟，中间休息5分钟。"
    raw = response((first, "major", "文博", "UPDATE", "改成"), intent="mixed")
    confirm = Mock(return_value=approved)
    turn, context = prepare(memory, q, raw, confirm)
    assert "独立任务" in context[0]["content"] and "历史" not in str(context)

    def generate():
        confirm.assert_not_called()
        return "两轮共 65 分钟。我不会保存。需要我帮你保存这个专业吗？"

    answer = turn.respond(generate)
    assert answer == "两轮共 65 分钟。\n\n" + turn.write_summary
    assert ("已保存" in answer) == approved and ("已取消" in answer) != approved
    assert memory.get_profile().major == ("文博" if approved else "历史")
    confirm.assert_called_once()


def test_mixed_keeps_task_followup_and_code(memory):
    first = "我专业改成应用数学了。"
    q = first + "请给我一句选课建议和一行示例代码。"
    raw = response((first, "major", "应用数学", "UPDATE", "改成"), intent="mixed")
    turn, _ = prepare(memory, q, raw, lambda _: True)
    task = '先学线代。需要一份专业课清单吗？\n\n    print("我无法修改专业")'
    result = turn.respond(lambda: "我没有可用的专业修改工具。你还要把专业改成数学吗？" + task)
    assert result == task + "\n\n" + turn.write_summary
    assert memory.get_profile().major == "应用数学"


def test_one_local_receipt_in_history_even_if_database_fails(memory, monkeypatch):
    q = "实验室里的称呼以后统一换成阿帆。"
    model = Mock(return_value=response((q, "name", "阿帆", "UPDATE", "统一换成")))
    monkeypatch.setattr(memory, "update_profile", Mock(side_effect=SQLAlchemyError("不应显示")))
    histories = []

    def generate(messages):
        histories.append(messages)
        if len(histories) > 1:
            return "继续。"
        turn = MemoryTurn(
            memory,
            today=TODAY,
            memory_agent=MemoryAgent(model),
            confirm=lambda _: True,
            notify=lambda _: None,
        )
        turn.prepare_messages(messages)
        return turn.respond(pytest.fail)

    agent = CampusAgent(generate, memory=memory)
    answer = agent.chat(q)
    agent.chat("继续")
    assert answer.count("保存失败") == 1 and "不应显示" not in answer
    assert histories[1][2] == {"role": "assistant", "content": answer}
    assert memory.get_profile() is None


def test_cli_only_calls_chat_for_independent_task(tmp_path, monkeypatch, capsys):
    path = tmp_path / "cli.db"
    first = "我的学校是青松大学。"
    other = "我的学校是湖海大学。"
    correction = "我转学了，学校那一栏换成湖海大学。"
    task = "给我一个选课建议。"
    model = Mock(
        side_effect=[
            response((first, "university", "青松大学", "ASK", None)),
            response((other, "university", "湖海大学", "ASK", None)),
            response((correction, "university", "湖海大学", "UPDATE", "换成")),
        ]
    )
    prompts = []
    lines = iter([first, "确认", other, correction, "确认", task, "/exit"])

    def read(prompt):
        if "输入“确认”" in prompt:
            prompts.append(prompt)
        return next(lines)

    chat = Mock(return_value="先看课程大纲。")
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr("builtins.input", read)
    monkeypatch.setattr(main, "request_memory", model)
    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=chat))
    main.main()
    output = capsys.readouterr().out
    assert len(prompts) == 2 and "青松大学" in prompts[1]
    assert output.count("本机已保存个人资料") == 2 and output.count("？") == 1
    assert [call.args[1] for call in model.call_args_list] == [first, other, correction]
    chat.assert_called_once()
    history = chat.call_args.args[0]
    assert history[-1]["content"] == task
    assert [msg["content"] for msg in history if msg["role"] == "assistant"] == [
        line.removeprefix("校园助手：")
        for line in output.splitlines()
        if line.startswith("校园助手：")
    ][:3]
    assert "原值" not in str(history) and "原值" not in output
    with open_database(path) as sessions:
        assert MemoryManager(sessions).get_profile().university == "湖海大学"
