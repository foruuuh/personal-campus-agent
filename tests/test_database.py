from datetime import date, time, timedelta

import pytest
from app.db.database import open_database
from app.db.models import StudyPreference, User
from app.db.profiles import (
    StudySettings,
    clear_preferences,
    get_preferences,
    save_profile,
    set_preferences,
)
from app.memory import MemoryManager
from app.profile_commands import local_command
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

TODAY = date(2026, 12, 15)
TOMORROW = TODAY + timedelta(days=1)


@pytest.fixture
def sessions(tmp_path):
    with open_database(tmp_path / "test.db") as factory:
        yield factory


def test_reopen_after_dispose(tmp_path):
    path = tmp_path / "local" / "campus.db"
    with open_database(path) as sessions, sessions.begin() as s:
        save_profile(s, 1, "小明", "计算机", 2)
        set_preferences(s, 1, study_end=time(21), focus_minutes=45, break_minutes=10)
        set_preferences(s, 1, only_on=TODAY, study_end=time(22))

    with open_database(path) as sessions, sessions() as s:
        user = s.get(User, 1)
        assert (user.name, user.major, user.grade) == ("小明", "计算机", 2)
        assert len(user.preferences) == 2
        assert get_preferences(s, 1, TODAY) == StudySettings(time(22), 45, 10)
        assert get_preferences(s, 1, TOMORROW) == StudySettings(time(21), 45, 10)


def test_updates_clear_and_user_isolation(sessions):
    with sessions.begin() as s:
        for user_id in (1, 2):
            save_profile(s, user_id, "同名")
            set_preferences(s, user_id, focus_minutes=45, break_minutes=10)
        save_profile(s, 1, "小明", "数学", 3)
        set_preferences(s, 1, only_on=TODAY, study_end=time(22))
        set_preferences(s, 1, only_on=TODAY, break_minutes=0)
        set_preferences(s, 1, study_end=time(20, 30), focus_minutes=30)
        assert s.scalar(select(func.count()).select_from(StudyPreference)) == 3
        assert get_preferences(s, 1, TODAY) == StudySettings(time(22), 30, 0)
        assert get_preferences(s, 2, TODAY) == StudySettings(None, 45, 10)
        clear_preferences(s, 1, TODAY)
        assert get_preferences(s, 1, TODAY) == StudySettings(time(20, 30), 30, 10)

    with sessions.begin() as s:
        assert s.get(User, 1).grade == 3
        s.delete(s.get(User, 1))
    with sessions() as s:
        assert get_preferences(s, 1) == StudySettings()
        assert get_preferences(s, 2).focus_minutes == 45


@pytest.mark.parametrize("day", [None, TODAY])
def test_duplicate_scope_is_rejected_by_sqlite(sessions, day):
    with sessions.begin() as s:
        save_profile(s, 1, "小明")
        set_preferences(s, 1, only_on=day, study_end=time(21))
    with pytest.raises(IntegrityError), sessions.begin() as s:
        s.add(StudyPreference(user_id=1, only_on=day, study_end=time(22)))


def test_foreign_keys_and_rollback(sessions):
    with sessions() as first, sessions() as second:
        for s in (first, second):
            assert s.scalar(text("PRAGMA foreign_keys")) == 1

    with pytest.raises(IntegrityError), sessions.begin() as s:
        save_profile(s, 1, "小明")
        s.add(StudyPreference(user_id=99, focus_minutes=45))

    with sessions() as s:
        assert s.get(User, 1) is None


@pytest.mark.parametrize(
    "values", [{"focus_minutes": 0}, {"break_minutes": -1}, {"focus_minutes": True}, {}]
)
def test_reject_invalid_values(sessions, values):
    with pytest.raises(ValueError), sessions.begin() as s:
        save_profile(s, 1, "小明")
        set_preferences(s, 1, **values)


def test_local_commands(sessions):
    memory = MemoryManager(sessions, user_id=1)

    def run(line, yes=False):
        return local_command(memory, line, today=TODAY, confirm=lambda _: yes)

    assert "未设置" in run("/prefs")
    assert "计算机" in run("/profile 小明 计算机 2")
    run("/prefs 21:00 45 10")
    run("/prefs 今天 22:00")
    assert "22:00" in run("/prefs 2026-12-15")
    assert "21:00" in run("/prefs 明天")
    assert "专注 45 分钟" in run("/prefs 今天")
    assert "取消" in run("/prefs 今天 reset")
    assert "21:00" in run("/prefs 今天 reset", yes=True)
    assert "取消" in run("/profile delete")
    assert "小明" in run("/profile")
    run("/profile delete", yes=True)
    assert "未设置" in run("/prefs")
    assert "还没有" in run("/profile")


def test_invalid_command_preserves_profile(sessions):
    memory = MemoryManager(sessions, user_id=1)
    with pytest.raises(ValueError):
        local_command(memory, "/prefs 21:00 0 10", today=TODAY, confirm=None)
    with sessions() as s:
        assert s.get(User, 1) is None


def test_chat_does_not_send_local_commands_or_saved_data(tmp_path, monkeypatch, capsys):
    import sys
    from types import SimpleNamespace

    import main

    requests = []

    def fake_generate(messages, *, tools):
        assert "get_user_profile" in tools
        requests.append(messages)
        return "你好"

    monkeypatch.setenv("CAMPUS_DB_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setitem(
        sys.modules, "app.llm.client", SimpleNamespace(generate_reply=fake_generate)
    )
    monkeypatch.setattr(sys, "argv", ["main.py"])
    lines = iter(
        [
            "/profile 测试用户 音乐 2",
            "/prefs 21:00 45 10",
            "/prefs 今天",
            "你好",
            "/clear",
            "/profile",
            "/exit",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda prompt: next(lines))
    main.main()
    assert len(requests) == 1
    assert requests[0][1:] == [{"role": "user", "content": "你好"}]
    assert "测试用户" not in requests[0][0]["content"]
    output = capsys.readouterr().out
    assert output.count("专注 45 分钟") == 2
    assert output.count("测试用户") == 2
