"""桌面和终端的个人模式。模拟 HTTP，检查下一轮请求、确认次数及真实 SQLite 归档。"""

from datetime import date, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.conversation import create_agent
from app.db.history import MAIN, ChatScope, History
from app.db.tasks import TaskDraft
from app.memory import MemoryManager
from app.memory.schemas import LiveExtraction, PortraitPlan
from app.permissions import PermissionManager

from . import BODY, LECTURE
from .test_notice_flow import DETAIL, MARK, step
from .test_scenarios import SEARCH, results


@pytest.fixture
def personal(memory):
    return MemoryManager(memory.board.sessions, scope=MAIN, personal_mode=True)


def ask(memory, api, question, *responses, confirm=pytest.fail, extract=None):
    history = History(memory.board.sessions)
    key = uuid4().hex
    epoch = memory.sync_context()
    agent = create_agent(
        memory,
        interaction_id=key,
        confirm=confirm,
        notify=pytest.fail,
        auto_extract=bool(extract),
        extract=extract,
        archive=True,
    )
    start = len(api.requests)
    api.responses.extend(responses)
    answer = agent.chat(question)
    assert not api.responses
    memory.archive_turn(
        history,
        memory.context.chat_id,
        question,
        answer,
        interaction_id=key,
        epoch=epoch,
        notify=pytest.fail,
    )
    return answer, api.requests[start:]


def reopen(memory):
    other = MemoryManager(memory.board.sessions, scope=memory.scope, personal_mode=True)
    other.resume_chat(memory.context.chat_id)
    return other


def test_original_task_question_and_clarification_survive_restart_and_one_confirmation(
    personal, api
):
    yesterday = str(date.today() - timedelta(days=1))
    for title in ("开组会", "组会报告"):
        personal.board.save(TaskDraft(title=title, due=yesterday))
    ask(personal, api, "帮我看下小巴", {"content": "小巴还有 200 米。"})
    q = "帮我把逾期的代办删了"
    reply = "开组会和组会报告都逾期了。你要删这两条吗？"
    ask(personal, api, q, step("list_tasks", period="逾期", purpose="read"), {"content": reply})
    restored = reopen(personal)
    approve = Mock(return_value=True)
    receipt, requests = ask(
        restored, api, "对", step("delete_tasks", targets="shown"), confirm=approve
    )
    assert [m["content"] for m in requests[0]["messages"][-3:]] == [q, reply, "对"]
    assert "上轮待办查询" not in str(requests[0]["messages"])
    assert approve.call_count == 1 and approve.call_args.args[0].startswith("将删除 2 项")
    assert "已取消" in receipt and not personal.board.tasks()
    restored = reopen(restored)
    _, follow = ask(restored, api, "刚处理了哪些？", {"content": "已移至已取消。"})
    assert follow[0]["messages"][-2]["content"] == receipt


@pytest.mark.parametrize("approved", [False, True])
def test_task_origin_same_chat_or_other_topic(personal, api, approved):
    sessions = personal.board.sessions
    topic = History(sessions).create_topic("开题")
    scoped = MemoryManager(sessions, scope=ChatScope(topic_id=topic.id), personal_mode=True)
    question = "记下提交申请，原因是导师要出差。"
    write = Mock(return_value=True)
    ask(scoped, api, question, step("save_task", title="提交申请"), confirm=write)
    assert write.call_count == 1
    task = scoped.board.tasks()[0]
    calls = [
        step("list_tasks", purpose="read"),
        step("read_task_source", task_id=task.id, version=task.version),
    ]
    response = {"content": "因为导师要出差。"}
    _, requests = ask(reopen(scoped), api, "为什么要提交？", *calls, response)
    assert results(requests[-1])["read_task_source"]["quote"] == question

    check = Mock(return_value=approved)
    answer, requests = ask(
        personal,
        api,
        "查看开题专题里提交申请的原话",
        *calls,
        *([response] if approved else []),
        confirm=check,
    )
    assert check.call_count == 1 and "任务原话" in check.call_args.args[0]
    assert "导师要出差" not in str(requests[:2])
    assert ("导师要出差" in answer) == approved
    assert not personal.allow_context
    after = reopen(personal)
    _, follow = ask(after, api, "继续", {"content": "好的。"})
    assert "导师要出差" not in str(follow)


def test_notice_analysis_body_and_read_mark_no_dialog(personal, api, notices):
    answer, requests = ask(
        personal,
        api,
        "解释这场讲座",
        step(SEARCH, keyword="微众", analyze=True),
        step(DETAIL),
        {"content": "讨论远程工作。"},
    )
    assert LECTURE in str(requests[1]) and BODY in str(requests[2])
    assert "讨论远程工作" in answer and notices.unread_count() == 4
    receipt, follow = ask(reopen(personal), api, "把这条标成已读", step(MARK, read=True))
    assert follow[0]["messages"][-2]["content"] == answer
    assert "已读" in receipt and notices.unread_count() == 3


def test_relevant_portrait_uses_only_enabled_items(personal, api):
    personal.portrait.edit(scene="general", category="interest", value="天文观测", local_only=False)
    personal.portrait.edit(scene="general", category="interest", value="模型制作", local_only=True)

    def extract(*_):
        return LiveExtraction(
            intent="none",
            candidates=[],
            decisions={},
            portrait=PortraitPlan(scene="general", use=["interest"]),
        )

    _, requests = ask(personal, api, "推荐周末活动", {"content": "可以去看星星。"}, extract=extract)
    assert "天文观测" in str(requests) and "模型制作" not in str(requests)
    assert reopen(personal).get_messages()[-1]["content"] == "可以去看星星。"


def test_permissions_do_not_auto_approve_new_tools_or_expired_requests():
    check = Mock(return_value=False)
    permissions = PermissionManager(check, personal_mode=True)
    assert permissions.approve("tasks.read", "读取")
    for action in ("tasks.write", "tasks.source", "profile.write", "unknown.read"):
        assert not permissions.approve(action, "核对")
    assert check.call_count == 4
    expired = PermissionManager(pytest.fail, current=lambda: False, personal_mode=True)
    assert not expired.approve("notices.detail", "读取")


def test_default_search_gives_model_titles_before_choosing_a_notice(personal, api, notices):
    answer, requests = ask(
        personal,
        api,
        "找一下 AI 讲座并解释微众那场",
        step(SEARCH, category="讲座", keyword="AI"),
        step(DETAIL, position=2),
        {"content": "这次讨论工作的远程协作。"},
    )
    titles = results(requests[1])[SEARCH]["titles"]
    assert titles[1] == {"position": 2, "title": LECTURE}
    assert BODY not in str(requests[1]) and BODY in str(requests[2])
    assert answer.count(LECTURE) == 1


def test_locate_then_edit_asks_only_when_saving(personal, api):
    task = personal.board.save(TaskDraft(title="小组汇报"))
    confirm = Mock(return_value=True)
    receipt, requests = ask(
        personal,
        api,
        "把小组汇报改成高优先级",
        step("list_tasks", purpose="locate", title="小组"),
        step("save_task", task_id=task.id, priority="high"),
        confirm=confirm,
    )
    assert results(requests[1])["list_tasks"]["tasks"][0]["title"] == "小组汇报"
    assert confirm.call_count == 1 and confirm.call_args.args[0].startswith("将保存任务")
    assert "高优先级" in receipt
    assert reopen(personal).get_messages()[-1]["content"] == receipt
