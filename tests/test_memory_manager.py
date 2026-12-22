"""用临时 SQLite 文件验证一个用户、一次会话和一次提问的边界。"""

import json
from datetime import date, time

import pytest
from app.agent import CampusAgent
from app.db.database import open_database
from app.db.profiles import StudySettings
from app.memory import MemoryManager
from app.memory.tools import build_chat_tools
from app.profile_commands import local_command

TODAY = date(2026, 12, 15)


@pytest.fixture
def sessions(tmp_path):
    with open_database(tmp_path / "manager.db") as factory:
        yield factory


def test_conversation_window_and_clear(sessions):
    memory = MemoryManager(sessions, user_id=7, max_turns=2)
    memory.update_profile(name="小北", university="示例大学")
    memory.set_preferences(focus_minutes=45, break_minutes=0)
    requests = []

    def reply(messages):
        requests.append(messages)
        return "收到"

    agent = CampusAgent(generate=reply, memory=memory)
    for question in ["第一问", "第二问", "第三问"]:
        agent.chat(question)
    assert agent.turn_count == memory.turn_count == 2
    assert [m["content"] for m in memory.get_messages()] == ["第二问", "收到", "第三问", "收到"]
    assert requests[1][1:] == [
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "收到"},
        {"role": "user", "content": "第二问"},
    ]
    assert "示例大学" not in str(requests)
    agent.clear_memory()
    assert memory.get_messages() == []
    assert memory.get_profile().university == "示例大学"
    assert memory.get_preferences() == StudySettings(None, 45, 0)


def test_local_commands_and_tools_use_the_same_account(sessions):
    memory = MemoryManager(sessions, user_id=7)
    other = MemoryManager(sessions, user_id=1)
    other.set_preferences(focus_minutes=25, break_minutes=5)
    local_command(memory, "/prefs 21:00 45 10", today=TODAY, confirm=pytest.fail)
    tools = build_chat_tools(memory, today=TODAY, confirm=lambda _: True, notify=lambda _: None)
    result = tools.execute(
        "get_study_preferences", '{"scope":"今天","fields":["focus_minutes"]}'
    ).content
    assert json.loads(result) == {"status": "ok", "focus_minutes": 45}

    result = tools.execute(
        "propose_preference_update", '{"scope":"今天","break_minutes":0}'
    ).content
    assert json.loads(result) == {"status": "saved"}
    assert "休息 0 分钟" in local_command(memory, "/prefs 今天", today=TODAY, confirm=pytest.fail)
    assert memory.clear_preferences(TODAY) == StudySettings(time(21), 45, 10)
    assert memory.turn_count == 0
    memory.delete_profile()
    assert memory.get_profile() is None
    assert memory.get_preferences() == StudySettings()
    assert other.get_preferences() == StudySettings(None, 25, 5)


def test_two_sessions_share_only_persistent_memory(sessions):
    first = MemoryManager(sessions, user_id=5)
    second = MemoryManager(sessions, user_id=5)
    first.add_turn("第一段对话", "你好")
    original = first.update_profile(name="小北", major="数学")
    assert second.get_messages() == []
    assert second.get_profile() == original
    second.update_profile(major="物理")
    assert original.major == "数学"
    assert first.get_profile().major == "物理"


def test_saved_profile_survives_failed_final_answer(sessions):
    memory = MemoryManager(sessions, user_id=7)

    def fail_after_save(messages):
        tools = build_chat_tools(memory, today=TODAY, confirm=lambda _: True, notify=lambda _: None)
        result = tools.execute("propose_profile_update", '{"name":"小北"}').content
        assert json.loads(result) == {"status": "saved"}
        raise TimeoutError("模拟最终请求超时")

    agent = CampusAgent(generate=fail_after_save, memory=memory)
    with pytest.raises(TimeoutError):
        agent.chat("请记住我叫小北")
    assert memory.turn_count == 0
    assert memory.get_profile().name == "小北"


def test_short_term_only_does_not_open_a_database(tmp_path, monkeypatch):
    path = tmp_path / "unused.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    memory = MemoryManager()
    memory.add_turn("你好", "你好")
    assert memory.turn_count == 1
    with pytest.raises(RuntimeError, match="未连接数据库"):
        memory.get_profile()
    assert not path.exists()
    with pytest.raises(ValueError, match="max_turns"):
        CampusAgent(generate=pytest.fail, memory=memory, max_turns=2)
