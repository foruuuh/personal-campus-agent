"""真实 SDK 请求配对与 SQLite，使用离线模型数据和虚构公文。"""

from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.campus.szu import BoardError, NoticeDetail, NoticePreview
from app.campus.szu.query import register_notice_tool
from app.campus.szu.schemas import DetailFetch
from app.db.history import MAIN, History
from app.db.tasks import TaskDraft
from app.memory import MemoryManager
from app.memory.tools import MemoryTurn
from app.working_memory import NoticeFocus, TaskFocus

from . import BODY, LECTURE
from .test_scenarios import SEARCH, call, results

DETAIL = "get_notice_detail"
MARK = "mark_notice_read"


def step(name, **kwargs):
    return {"tool_calls": [call(name, name, **kwargs)]}


def test_detail_and_task_and_back_with_fresh_consent(chat, memory, confirm, notices):
    memory.board.save(TaskDraft(title="准备答辩", progress="准备文稿"))
    confirm.side_effect = [True, True, True]
    chat(
        "查微众讲座并解释",
        step(SEARCH, keyword="微众"),
        step(DETAIL),
        {"content": "讨论工作压力。"},
    )
    _, requests = chat("跟我的任务有什么冲突？", step("list_tasks"), {"content": "准备答辩"})
    assert BODY not in str(requests) and "工作压力" not in str(requests)
    assert isinstance(memory.focus, TaskFocus) and memory.related.selected == 1
    snapshot = memory.query_snapshot(memory.context_epoch())
    assert BODY not in snapshot and "准备答辩" not in snapshot and LECTURE not in snapshot
    saved = History(notices.sessions).append(
        None,
        "问题",
        "回答",
        scope=MAIN,
        allow_context=False,
        epoch=memory.context_epoch(),
        last_query=snapshot,
    )
    reopened = MemoryManager(notices.sessions, scope=MAIN)
    reopened.resume_chat(saved.id)
    assert reopened.focus == memory.focus and reopened.related == memory.related
    _, requests = chat("回到那场讲座，能再通俗点吗？", step(DETAIL), {"content": "讨论远程工作。"})
    assert BODY not in str(requests[0]) and "已选第 1 项" in str(requests[0])
    assert "已读过正文" in str(requests[0])
    assert results(requests[-1])[DETAIL]["body"] == BODY
    assert "准备答辩" not in str(requests) and confirm.call_count == 3
    assert isinstance(memory.focus, NoticeFocus)
    chat("换个话题", {"content": "好。"})
    assert memory.focus is memory.related is None


def test_denial_terminates_batch_and_never_replays_body(chat, memory, notices, confirm):
    confirm.side_effect = [False]
    question = "说说微众讲座再标为已读"
    unread = notices.unread_count()
    reply, requests = chat(
        question,
        step(SEARCH, keyword="微众"),
        {"tool_calls": [call("body", DETAIL), call("mark", MARK, read=True)]},
    )
    assert "已取消" in reply and len(requests) == 2
    assert LECTURE not in str(requests) and BODY not in str(requests)
    assert memory.focus is None and not memory.get_messages()
    assert confirm.call_count == 1 and notices.unread_count() == unread


def test_no_guessing_when_ambiguous_and_no_raw_id_or_url(chat, memory, notices, confirm):
    _, requests = chat(
        "最近的 AI 公文，讲讲其中一条",
        step(SEARCH, keyword="AI"),
        {
            "tool_calls": [
                call("guess", DETAIL),
                call("id", DETAIL, notice_id="1"),
                call("url", DETAIL, url="https://invalid.example/"),
                call("bad", DETAIL, position=7),
            ]
        },
        {"content": "你想了解哪一条？"},
    )
    last = results(requests[-1])
    assert last["guess"]["status"] == last["bad"]["status"] == "needs_selection"
    assert "error" in last["id"] and "error" in last["url"]
    assert BODY not in str(requests) and LECTURE not in str(requests)
    assert memory.focus.selected is None and not confirm.called


def test_same_batch_search_detail_and_duplicate_get_one_preview(chat, notices, confirm):
    confirm.side_effect = [True]
    _, requests = chat(
        "介绍微众讲座",
        {
            "tool_calls": [
                call("find", SEARCH, keyword="微众"),
                call("first", DETAIL),
                call("again", DETAIL),
            ]
        },
        {"content": "讨论工作压力。"},
    )
    data = results(requests[-1])
    assert data["find"]["matched"] == 1 and BODY not in str(data["find"])
    assert data["first"] == data["again"] and data["first"]["body"] == BODY
    assert confirm.call_count == 1


def update_detail(inbox, value):
    inbox.read_notice(
        "1",
        client=SimpleNamespace(
            get_detail=lambda _: NoticeDetail(notice_id="1", body=value, location="模拟地点")
        ),
        refresh=True,
        mark_read=False,
    )


def test_changed_body_while_confirming_is_never_sent(chat, notices, confirm, memory):
    def replace(prompt):
        update_detail(notices, "更新后的内容")
        return True

    confirm.side_effect = replace
    reply, requests = chat("介绍微众讲座", step(SEARCH, keyword="微众"), step(DETAIL))
    assert "变化" in reply and BODY not in str(requests) and "更新后" not in str(requests)
    assert len(requests) == 2 and memory.focus is None


def test_detail_preview_includes_exact_excerpt_and_source(chat, notices, confirm):
    update_detail(notices, "开头" + "甲" * 2500 + "不在摘录中" + "乙" * 1800 + "结尾")
    confirm.side_effect = [True]
    reply, requests = chat(
        "微众讲座具体讲什么？",
        step(SEARCH, keyword="微众"),
        step(DETAIL),
        {"content": "根据摘录，内容如下。"},
    )
    data = results(requests[-1])[DETAIL]
    assert data["truncated"] and data["body"].startswith("开头") and data["body"].endswith("结尾")
    assert data["body"] in confirm.call_args.args[0] and "不在摘录中" not in str(requests)
    assert data["location"] == "模拟地点"
    assert data["url"] in reply and data["url"] in confirm.call_args.args[0]


@pytest.mark.parametrize("approve", [True, False])
def test_mark_selected_notice_requires_local_preview(chat, notices, confirm, approve):
    before = notices.unread_count()
    confirm.side_effect = [approve]
    reply, requests = chat(
        "把微众讲座标为已读", step(SEARCH, keyword="微众"), step(MARK, read=True)
    )
    assert notices.unread_count() == before - int(approve)
    assert LECTURE in confirm.call_args.args[0] and LECTURE not in str(requests)
    assert ("已读" if approve else "取消") in reply and confirm.call_count == 1


def test_refresh_and_failed_background_fetch_only_once_per_turn(memory, notices):
    confirm = Mock(return_value=True)
    turn = MemoryTurn(memory, today=date.today(), notify=pytest.fail, confirm=confirm)
    fetch = Mock(side_effect=BoardError("内部异常"))
    refresh = Mock(return_value="已同步。")
    register_notice_tool(turn, refresh, fetch)
    turn.tools.execute("sync_szu_notices", "{}")
    turn.tools.execute(SEARCH, '{"keyword":"AI 论坛", "refresh":true}')
    for _ in range(2):
        result = turn.tools.execute(DETAIL, "{}")
        assert result.status == "partial"
        assert "内部异常" not in result.content and "AI 论坛" in result.content
    confirm.assert_called_once()
    assert "内部异常" not in confirm.call_args.args[0] and "AI 论坛" in confirm.call_args.args[0]
    fetch.assert_called_once_with("2")
    refresh.assert_called_once()


def test_clear_during_preview_revokes_grant_in_same_scope(chat, notices, confirm, memory):
    def reset(prompt):
        memory.clear_short_term()
        return True

    confirm.side_effect = reset
    reply, requests = chat("介绍微众讲座", step(SEARCH, keyword="微众"), step(DETAIL))
    assert "已取消" in reply and BODY not in str(requests)
    assert not memory.allow_context and memory.focus is None


def test_notice_changed_before_mark_cannot_apply_old_confirmation(chat, notices, confirm):
    def change(prompt):
        notices.mark_read("1")
        return True

    confirm.side_effect = change
    reply, requests = chat("微众讲座标为已读", step(SEARCH, keyword="微众"), step(MARK, read=True))
    assert "已变化" in reply and LECTURE not in str(requests)


@pytest.mark.parametrize("analyze", [True, False])
def test_uncached_lecture_shares_only_authorized_list_fields(chat, memory, confirm, analyze):
    item = NoticePreview(
        notice_id="15",
        title="模拟讲座 · AI and Employee Well-being Research",
        category="学术讲座",
        listed_on=date(2026, 12, 22),
        event_time="2026/12/24 10:00:00",
        location="模拟校区 · 501室",
    )
    memory.inbox.sync(
        SimpleNamespace(
            get_latest=lambda **kw: [item],
            get_notices=lambda name: [item] if name == item.category else [],
        )
    )
    confirm.side_effect = [True]
    reply, requests = chat(
        "刚才那场讲座，可以简单说说吗？",
        step(SEARCH, keyword="讲座", analyze=analyze),
        step(DETAIL),
        {"content": "从标题看，主题是人工智能与员工幸福感。"},
    )
    confirm.assert_called_once()
    preview = confirm.call_args.args[0]
    data = results(requests[-1])[DETAIL]
    assert data["status"] == "partial" and "未读取正文" in data["source"] and "body" not in data
    assert data["reason"] == DetailFetch.CACHE_ONLY.value
    assert data["listed_on"] == "2026-12-22" and data["event_time"] == item.event_time
    assert data["location"] == item.location and data["title"] == item.title
    for value in (item.title, item.event_time, item.location, item.url):
        assert value in preview and value in reply
        assert value not in str(requests[0])
        assert (value in str(requests[1])) == analyze
    assert not memory.get_messages() and memory.inbox.unread_count() == 1
    assert memory.focus.view == "list" and memory.focus.selected == 1
    _, following = chat("谢谢", {"content": "不客气。"})
    assert item.title not in str(following) and item.location not in str(following)


def test_declining_list_fallback_displays_only_locally(chat, notices, confirm, memory):
    confirm.side_effect = [False]
    reply, requests = chat("简要介绍论坛", step(SEARCH, keyword="论坛"), step(DETAIL))
    assert len(requests) == 2 and confirm.call_count == 1
    assert "已取消共享" in reply and "AI 论坛" in reply
    assert "AI 论坛" not in str(requests) and "view.asp?id=2" not in str(requests)
    assert memory.focus is None and not memory.get_messages()


@pytest.mark.parametrize(
    "status", [DetailFetch.LOGIN_REQUIRED, DetailFetch.BUSY, DetailFetch.TIMEOUT]
)
def test_detail_status_reports_specific_reason_without_exposing_unapproved_content(
    memory, notices, status
):
    confirm = Mock(return_value=True)
    turn = MemoryTurn(memory, today=date.today(), notify=pytest.fail, confirm=confirm)
    register_notice_tool(turn, fetch_detail=lambda _: status)
    turn.tools.execute(SEARCH, '{"keyword":"论坛"}')
    result = turn.tools.execute(DETAIL, "{}")
    assert result.status == "partial" and status.value in result.content
    assert status.value in confirm.call_args.args[0]
    assert "AI 论坛" in result.content and LECTURE not in result.content
