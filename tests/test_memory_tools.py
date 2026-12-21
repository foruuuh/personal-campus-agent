import json
import logging
from datetime import date, time, timedelta

import pytest

from app.agent import CampusAgent
from app.db.database import open_database
from app.db.models import User
from app.db.profiles import StudySettings, get_preferences, save_profile, set_preferences
from app.memory.tools import build_chat_tools
from app.tool_calling import registry, run_with_tools

TODAY = date(2026, 12, 15)
TOMORROW = TODAY + timedelta(days=1)
SAVE = "propose_preference_update"
READ = "get_study_preferences"
PROFILE = "get_user_profile"


@pytest.fixture
def sessions(tmp_path):
    with open_database(tmp_path / "test.db") as factory:
        yield factory


def new_turn(sessions, confirm=pytest.fail, notify=lambda message: None):
    return build_chat_tools(sessions, user_id=1, today=TODAY, confirm=confirm, notify=notify)


def execute(tools, name, **args):
    return json.loads(tools.execute(name, json.dumps(args)))


def call(name, **args):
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


def test_restart_then_plan(tmp_path, caplog):
    """首次保存，退出程序。再次启动后模型按偏好选择计算工具。"""
    caplog.set_level(logging.INFO, logger="campus.trace")
    path = tmp_path / "campus.db"
    prompts = []
    notices = []

    def approve(message):
        prompts.append(message)
        return True

    def remember(messages, tool_choice):
        if messages[-1]["role"] == "user":
            return call(SAVE, scope="长期", focus_minutes=45, break_minutes=10, study_end="21:00")
        assert json.loads(messages[-1]["content"]) == {"status": "saved"}
        return {"content": "保存成功"}

    with open_database(path) as sessions:
        tools = new_turn(sessions, approve, notices.append)
        agent = CampusAgent(lambda messages: run_with_tools(messages, remember, tools=tools))
        assert agent.chat("记住我平时专注45分钟，休息10分钟，最晚学到21点") == "保存成功"
        assert len(notices) == 1 and "本机已保存" in notices[0]
        assert "长期" in prompts[0] and "21:00" in prompts[0]

    def plan(messages, tool_choice):
        assert tool_choice == "auto"
        if messages[-1]["role"] == "user":
            assert len(messages) == 2
            return call(READ, scope="今天", fields=["focus_minutes", "break_minutes"])
        data = json.loads(messages[-1]["content"])
        if messages[-1]["tool_call_id"] == READ:
            assert data.pop("status") == "ok"
            assert data == {"focus_minutes": 45, "break_minutes": 10}
            return call("study_time", sessions=3, **data)
        return {"content": f"共 {data['total']} 分钟"}

    with open_database(path) as sessions:
        tools = new_turn(sessions, approve)
        agent = CampusAgent(lambda messages: run_with_tools(messages, plan, tools=tools))
        assert agent.chat("按我的习惯学三段要多久？") == "共 155 分钟"
        assert agent.turn_count == 1
    assert len(prompts) == 2 and "21:00" not in prompts[1] and "45" in prompts[1]
    assert "[Tool Call] study_time" in caplog.text
    assert "[Arguments]" not in caplog.text and "[Tool Result]" not in caplog.text


def test_partial_update_for_today_and_no_duplicate(sessions):
    with sessions.begin() as s:
        save_profile(s, 1, "小明", "计算机", 2)
        set_preferences(s, 1, study_end=time(21), focus_minutes=45, break_minutes=10)
    prompts = []

    def approve(message):
        prompts.append(message)
        return True

    tools = new_turn(sessions, approve)
    assert (
        execute(tools, SAVE, scope="今天", study_end="22:00", break_minutes=0)["status"] == "saved"
    )
    assert execute(tools, SAVE, scope="长期", study_end="23:00")["status"] == "skipped"
    assert len(prompts) == 1 and "仅 2026-12-15" in prompts[0] and "休息分钟数 0" in prompts[0]
    assert execute(tools, READ, scope="今天", fields=["study_end"])["study_end"] == "22:00"
    assert execute(tools, READ, scope="明天", fields=["study_end"])["study_end"] == "21:00"
    with sessions() as s:
        assert get_preferences(s, 1, TODAY) == StudySettings(time(22), 45, 0)
        assert get_preferences(s, 1, TOMORROW) == StudySettings(time(21), 45, 10)
        assert s.get(User, 1).major == "计算机"


def test_denied_write_does_not_create_user(sessions):
    tools = new_turn(sessions, lambda _: False)
    assert execute(tools, SAVE, scope="长期", focus_minutes=35) == {"status": "cancelled"}
    with sessions() as s:
        assert s.get(User, 1) is None


def test_denied_read_does_not_send_or_reprompt(sessions, caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    with sessions.begin() as s:
        save_profile(s, 1, "小明", "数学", 2)
        save_profile(s, 2, "小红", "物理", 3)
    prompts = []
    tools = new_turn(sessions, lambda message: prompts.append(message) or False)
    assert execute(tools, PROFILE, fields=["major"]) == {"status": "cancelled"}
    assert execute(tools, PROFILE, fields=["name"]) == {"status": "cancelled"}
    assert execute(tools, SAVE, scope="今天", study_end="23:00") == {"status": "cancelled"}
    assert len(prompts) == 1 and "数学" in prompts[0] and "小明" not in prompts[0]
    assert execute(new_turn(sessions, lambda _: True), PROFILE, fields=["major"]) == {
        "status": "ok",
        "major": "数学",
    }
    assert "数学" not in caplog.text
    assert PROFILE not in registry


@pytest.mark.parametrize(
    "name,args",
    [
        (PROFILE, {"fields": ["major"], "user_id": 2}),
        (PROFILE, {"fields": ["id"]}),
        (SAVE, {"scope": "长期", "focus_minutes": 30, "confirmed": True}),
        (SAVE, {"scope": "长期"}),
        (SAVE, {"study_end": "21:00"}),
        (SAVE, {"scope": "2026-02-30", "study_end": "22:00"}),
        (SAVE, {"scope": "长期", "study_end": "25:00"}),
        (SAVE, {"scope": "今天", "break_minutes": -1}),
        (SAVE, {"scope": "长期", "focus_minutes": True}),
    ],
)
def test_invalid_request_never_prompts(sessions, name, args):
    assert "error" in execute(new_turn(sessions), name, **args)
    with sessions() as s:
        assert s.get(User, 1) is None
