"""公文通主动查询、按本地画像推荐、一次性共享及增量提醒。"""

import json
import sys
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.campus.szu import NoticePreview
from app.campus.szu.query import NoticeQuery, register_notice_tool, search
from app.campus.szu.recommend import new_alerts, recommendations
from app.conversation import create_agent
from app.db.claims import SharePolicy
from app.db.database import open_database
from app.db.history import MAIN, History
from app.memory import MemoryManager
from app.memory.tools import MemoryTurn
from app.profile_commands import local_command
from app.tool_calling import run_with_tools

TODAY = date(2026, 12, 22)


def item(key, title, days=0, category="学术讲座"):
    return NoticePreview(
        notice_id=str(key), title=title, category=category, listed_on=TODAY - timedelta(days=days)
    )


def board(*items):
    return SimpleNamespace(
        get_latest=lambda **kw: list(items),
        get_notices=lambda name: [i for i in items if i.category == name],
    )


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "memory.db") as sessions:
        yield MemoryManager(sessions, scope=MAIN)


def test_dynamic_topics_respect_private_disabled_topic_and_owner(memory):
    inbox = memory.inbox
    inbox.sync(
        board(
            item(1, "计算机视觉讲座"),
            item(2, "奖学金评审"),
            item(3, "机器人挑战赛"),
            item(4, "摄影比赛"),
        )
    )
    memory.update_profile(research_direction="计算机视觉")
    p = memory.portrait
    p.edit(scene="study", category="goal", value="申请奖学金", local_only=False)
    p.edit(scene="general", category="interest", value="机器人", local_only=True)
    topic = History(inbox.sessions).create_topic("作品")
    p.edit(scene="study", category="interest", value="摄影", scope=topic.id, local_only=False)
    other = MemoryManager(inbox.sessions, user_id=2)
    other.update_profile(major="摄影")
    assert recommendations(other.inbox) == {}
    assert recommendations(inbox) == {"1": "研究方向 · 计算机视觉", "2": "目标 · 奖学金"}
    p.set_learning("goal", False)
    assert set(recommendations(inbox)) == {"1"}
    claim = next(c for c in memory.list_claims() if c.field == "research_direction")
    memory.set_policy(claim, SharePolicy.LOCAL)
    assert not recommendations(inbox)
    p.set_learning("goal", True)
    goal = next(e for e in p.entries() if e.category == "goal")
    p.edit(previous=goal, scene="study", category="goal", value="机器人", local_only=False)
    assert set(recommendations(inbox)) == {"3"}
    memory.delete_profile()
    assert not recommendations(inbox)


def test_notify_only_new_unread_matches_and_no_repeats_on_restart(tmp_path):
    path = tmp_path / "inbox.db"
    a, b, c = item(1, "AI 讲座"), item(2, "AI 大会"), item(3, "mail 服务")
    with open_database(path) as sessions:
        m = MemoryManager(sessions)
        m.portrait.edit(scene="study", category="interest", value="AI", local_only=False)
        inbox = m.inbox
        inbox.configure(interval=30, personalized=True, desktop_alerts=True)
        assert not new_alerts(inbox, inbox.sync(board(a)))
        second = inbox.sync(board(a, b, c))
        assert new_alerts(inbox, second) == ("2",)
        inbox.mark_read(2)
        assert new_alerts(inbox, second) == ()
        inbox.mark_read(2, read=False)
        assert not new_alerts(inbox, inbox.sync(board(a, b, c), force=True))
    with open_database(path) as sessions:
        inbox = MemoryManager(sessions).inbox
        settings = inbox.options()
        assert settings.interval == 30 and settings.last_sync and settings.desktop_alerts
        assert not new_alerts(inbox, inbox.sync(board(a, b, c)))
        assert not new_alerts(inbox, inbox.sync(board(a, item(2, "AI 更正"), c)))
        inbox.configure(interval=0, personalized=False, desktop_alerts=False)
        assert not recommendations(inbox)
        assert inbox.options().last_sync
        with pytest.raises(ValueError):
            inbox.configure(interval=-1, personalized=True, desktop_alerts=True)


def test_local_search_time_and_filters_and_literal_percent(memory):
    inbox = memory.inbox
    inbox.sync(
        board(
            item(1, "100% 视觉"),
            item(2, "视觉", 1),
            item(3, "视觉", 2),
            item(4, "视觉", 0, "教务教学"),
            item(5, "早期", 7),
        )
    )
    inbox.mark_read(1)
    command = local_command(
        memory, "/notices 讲座 本周 未读 视觉", today=TODAY, confirm=pytest.fail
    )
    assert "匹配 1 条" in command and "view.asp?id=2" in command
    assert search(inbox, NoticeQuery(keyword="%"), TODAY).count == 1
    assert search(inbox, NoticeQuery(period="近七天"), TODAY).count == 4
    assert search(inbox, NoticeQuery(period="今天"), TODAY).count == 2
    assert "没有可用的联网会话" in search(inbox, NoticeQuery(refresh=True), TODAY).text
    assert inbox.unread_count() == 4


@pytest.mark.parametrize("analyze,approval", [(False, False), (True, True), (True, False)])
def test_agent_search_tool_and_one_time_preview(memory, monkeypatch, analyze, approval):
    memory.update_profile(research_direction="视觉学习")
    memory.inbox.sync(board(item(1, "视觉学习首场研讨会"), item(2, "不匹配项")))
    calls = []
    refresh = Mock(return_value="已同步公文通。")
    confirm = Mock(return_value=approval)

    def request(messages, tool_choice):
        calls.append(messages)
        if len(calls) == 1:
            assert "首场研讨会" not in str(messages)
            return {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "szu",
                        "type": "function",
                        "function": {
                            "name": "search_szu_notices",
                            "arguments": json.dumps(
                                {"recommended": True, "refresh": True, "analyze": analyze}
                            ),
                        },
                    }
                ],
            }
        assert tool_choice == "auto"
        if not analyze:
            assert "首场研讨会" not in str(messages)
            assert json.loads(messages[-1]["content"])["shown"] == 1
            return {"content": "找到一条。"}
        assert approval
        assert "首场研讨会" in str(messages) and "不匹配项" not in str(messages)
        return {"content": "分析完成"}

    def generate(messages, *, tools):
        assert tools.is_available("search_szu_notices")
        return run_with_tools(messages, request, tools=tools)

    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=generate))
    agent = create_agent(
        memory, confirm=confirm, notify=pytest.fail, auto_extract=False, refresh_notices=refresh
    )
    answer = agent.chat("查查最新的公文通推荐")
    refresh.assert_called_once()
    assert confirm.call_count == int(analyze)
    assert len(calls) == 1 + int(not analyze or approval)
    if approval:
        assert "首场研讨会" in confirm.call_args.args[0] and answer == "分析完成"
    else:
        assert "首场研讨会" in answer and "不匹配项" not in answer
    assert not memory.allow_context and not memory.get_messages()
    assert memory.inbox.unread_count() == 2


def test_temporary_chat_cannot_access_inbox(memory, monkeypatch):
    temp = MemoryManager(memory.inbox.sessions, temporary=True)
    assert "非临时" in local_command(temp, "/notices", today=TODAY, confirm=pytest.fail)

    def generate(messages, *, tools):
        assert "search_szu_notices" not in tools
        return "临时对话"

    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=generate))
    create_agent(temp, confirm=pytest.fail, notify=pytest.fail, auto_extract=False).chat("查公文通")


@pytest.mark.parametrize("approved", [None, False, True], ids=["local", "deny", "share"])
def test_notice_result_keeps_references_local(memory, approved):
    memory.inbox.sync(board(item(1, "研讨会")))
    turn = MemoryTurn(memory, today=TODAY, confirm=lambda _: approved, notify=pytest.fail)
    register_notice_tool(turn)
    result = turn.tools.execute("search_szu_notices", json.dumps({"analyze": approved is not None}))
    assert result.terminate == (approved is False)
    assert ("研讨会" in result.content) == (approved is True)
    assert ("研讨会" in (result.local_reply or "")) == (approved is False)
    assert "filters" not in result.content
    if approved is False:
        assert result.status == "cancelled"
        assert result.details is None and turn.working.pending is None
    else:
        assert result.details == turn.working.pending
        assert result.details.items == ("1",)
