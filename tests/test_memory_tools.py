import json
import logging
from datetime import date, time, timedelta

import pytest

from app.agent import CampusAgent
from app.db.database import open_database
from app.db.models import User
from app.db.profiles import StudySettings, get_preferences, save_profile, set_preferences
from app.memory import MemoryManager
from app.memory.tools import build_chat_tools
from app.tool_calling import registry, run_with_tools

TODAY = date(2026, 12, 15)
TOMORROW = TODAY + timedelta(days=1)
SAVE = "propose_preference_update"
READ = "get_study_preferences"
PROFILE = "get_user_profile"
UPDATE = "propose_profile_update"


@pytest.fixture
def sessions(tmp_path):
    with open_database(tmp_path / "test.db") as factory:
        yield factory


@pytest.fixture
def memory(sessions):
    return MemoryManager(sessions, user_id=1)


def new_turn(memory, confirm=pytest.fail, notify=lambda message: None):
    return build_chat_tools(memory, today=TODAY, confirm=confirm, notify=notify)


def execute(tools, tool_name, **args):
    return json.loads(tools.execute(tool_name, json.dumps(args)))


def call(tool_name, **args):
    return {
        "role": "assistant",
        "tool_calls": [
            {
                "id": tool_name,
                "type": "function",
                "function": {"name": tool_name, "arguments": json.dumps(args)},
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
        memory = MemoryManager(sessions, user_id=1)
        tools = new_turn(memory, approve, notices.append)
        agent = CampusAgent(
            lambda messages: run_with_tools(messages, remember, tools=tools), memory=memory
        )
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
        memory = MemoryManager(sessions, user_id=1)
        tools = new_turn(memory, approve)
        agent = CampusAgent(
            lambda messages: run_with_tools(messages, plan, tools=tools), memory=memory
        )
        assert agent.chat("按我的习惯学三段要多久？") == "共 155 分钟"
        assert agent.turn_count == 1
    assert len(prompts) == 2 and "21:00" not in prompts[1] and "45" in prompts[1]
    assert "[Tool Call] study_time" in caplog.text
    assert "[Arguments]" not in caplog.text and "[Tool Result]" not in caplog.text


def test_partial_update_for_today_and_no_duplicate(sessions, memory):
    with sessions.begin() as s:
        save_profile(s, 1, "小明", "计算机", 2)
        set_preferences(s, 1, study_end=time(21), focus_minutes=45, break_minutes=10)
    prompts = []

    def approve(message):
        prompts.append(message)
        return True

    tools = new_turn(memory, approve)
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


def test_denied_write_does_not_create_user(sessions, memory):
    tools = new_turn(memory, lambda _: False)
    assert execute(tools, SAVE, scope="长期", focus_minutes=35) == {"status": "cancelled"}
    with sessions() as s:
        assert s.get(User, 1) is None


def test_denied_read_does_not_send_or_reprompt(sessions, memory, caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")
    with sessions.begin() as s:
        save_profile(s, 1, "小明", "数学", 2)
        save_profile(s, 2, "小红", "物理", 3)
    prompts = []
    tools = new_turn(memory, lambda message: prompts.append(message) or False)
    assert execute(tools, PROFILE, fields=["major"]) == {"status": "cancelled"}
    assert execute(tools, PROFILE, fields=["name"]) == {"status": "cancelled"}
    assert execute(tools, SAVE, scope="今天", study_end="23:00") == {"status": "cancelled"}
    assert len(prompts) == 1 and "数学" in prompts[0] and "小明" not in prompts[0]
    assert execute(new_turn(memory, lambda _: True), PROFILE, fields=["major"]) == {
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
def test_invalid_request_never_prompts(sessions, memory, name, args):
    assert "error" in execute(new_turn(memory), name, **args)
    with sessions() as s:
        assert s.get(User, 1) is None


@pytest.mark.parametrize("auto_recall", [True, False])
def test_profile_chat_and_restart(
    tmp_path, monkeypatch, capsys, caplog, auto_recall, decision_json
):
    """两次 CLI 运行分别保存和查询资料，模型只收到已授权的字段。"""
    import sys
    from types import SimpleNamespace

    import main

    path = tmp_path / "cli.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    monkeypatch.setattr(sys, "argv", ["main.py"] if auto_recall else ["main.py", "--no-recall"])
    caplog.set_level(logging.INFO, logger="campus.trace")
    prompts = []
    intro = "我叫小北，是示例大学信息学院电子信息专业的研究生二年级，研究方向是计算机视觉"
    extraction = decision_json(
        (
            intro,
            {
                "name": "小北",
                "university": "示例大学",
                "college": "信息学院",
                "major": "电子信息",
                "education_level": "graduate",
                "grade": 2,
                "research_direction": "计算机视觉",
            },
        )
    )
    monkeypatch.setattr(main, "request_memory", lambda *_: extraction)
    query = "帮我查一下保存的学历阶段和研究方向"
    lines = iter([intro, "确认", "/exit", "/profile", query, "确认", "/exit"])

    def enter(prompt):
        if "输入“确认”" in prompt:
            prompts.append(prompt)
        return next(lines)

    def request(messages, tool_choice):
        last = messages[-1]
        if last["role"] == "user":
            assert len(messages) == 2
            if last["content"] == intro:
                return call(
                    UPDATE,
                    name="小北",
                    university="示例大学",
                    college="信息学院",
                    major="电子信息",
                    education_level="graduate",
                    grade=2,
                    research_direction="计算机视觉",
                )
            if auto_recall:
                assert last["content"].endswith(query)
                assert json.loads(last["content"].splitlines()[1]) == {
                    "profile": {"education_level": "graduate", "research_direction": "计算机视觉"}
                }
                return {"content": "研究生，方向是计算机视觉"}
            assert last["content"] == query
            return call(PROFILE, fields=["education_level", "research_direction"])
        data = json.loads(last["content"])
        if last["tool_call_id"] == UPDATE:
            assert data == {"status": "saved"}
            return {"content": "已保存"}
        assert data == {
            "status": "ok",
            "education_level": "graduate",
            "research_direction": "计算机视觉",
        }
        return {"content": "研究生，方向是计算机视觉"}

    def generate(messages, *, tools):
        return run_with_tools(messages, request, tools=tools)

    monkeypatch.setattr("builtins.input", enter)
    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=generate))
    main.main()
    assert "本机已保存个人资料" in capsys.readouterr().out
    main.main()
    output = capsys.readouterr().out
    for value in [
        "小北",
        "示例大学",
        "信息学院",
        "电子信息",
        "研究生（未区分硕博）",
        "年级 2",
        "计算机视觉",
    ]:
        assert value in output and value in prompts[0]
        assert value not in caplog.text
    assert len(prompts) == 2 and "计算机视觉" in prompts[1] and "小北" not in prompts[1]
    assert caplog.text.count("[Tool Call] get_user_profile") == (0 if auto_recall else 1)
    assert UPDATE not in registry


def test_profile_patch_preserves_existing_values_and_preferences(sessions, memory):
    with sessions.begin() as s:
        save_profile(s, 1, "小北", "数学", 2)
        set_preferences(s, 1, focus_minutes=45)
        save_profile(s, 2, "同学")
    tools = new_turn(memory, lambda _: True)
    assert execute(
        tools, UPDATE, university="示例大学", education_level="master", research_direction="几何"
    ) == {"status": "saved"}
    assert execute(tools, UPDATE, name="不应写入")["status"] == "skipped"
    second = new_turn(memory, lambda _: True)
    assert execute(second, UPDATE, major=None, research_direction=" 图论 ")["status"] == "saved"
    with sessions.begin() as s:
        user = s.get(User, 1)
        assert (user.name, user.major, user.grade) == ("小北", "数学", 2)
        assert (user.university, user.education_level, user.research_direction) == (
            "示例大学",
            "master",
            "图论",
        )
        assert get_preferences(s, 1).focus_minutes == 45
        assert s.get(User, 2).university is None
        save_profile(s, 1, "小南", "数学", 3)
        assert user.university == "示例大学" and user.research_direction == "图论"


def test_decline_profile_and_no_prompt_for_missing_fields(sessions, memory):
    assert execute(new_turn(memory), PROFILE, fields=["major"]) == {"status": "not_set"}
    tools = new_turn(memory, lambda _: False)
    assert execute(tools, UPDATE, name="小北") == {"status": "cancelled"}
    assert execute(tools, UPDATE, name="再试") == {"status": "cancelled"}
    with sessions() as s:
        assert s.get(User, 1) is None
    with sessions.begin() as s:
        save_profile(s, 1, "我")
    assert execute(new_turn(memory), PROFILE, fields=["name"]) == {"status": "not_set"}


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"grade": None},
        {"name": "   "},
        {"grade": 0},
        {"grade": True},
        {"education_level": "unknown"},
        {"university": "学校\n确认"},
        {"major": "数学", "user_id": 2},
        {"name": "小北", "confirmed": True},
        {"name": "小北", "created_at": "2026-01-01"},
    ],
)
def test_bad_profile_request_never_prompts_or_writes(sessions, memory, args):
    assert "error" in execute(new_turn(memory), UPDATE, **args)
    with sessions() as s:
        assert s.get(User, 1) is None
