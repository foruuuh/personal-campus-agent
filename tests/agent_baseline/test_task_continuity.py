"""工具详情只在本轮共享。用真实客户端的离线请求检查聊天时间线与本机预览。"""

from datetime import date, timedelta

import pytest

from app.db.history import MAIN, ChatScope, History
from app.db.tasks import TaskDraft
from app.memory import MemoryManager
from app.working_memory import PausedTasks, PendingDelete

from .test_notice_flow import step

TODAY = date.today()
YESTERDAY = str(TODAY - timedelta(days=1))
QUESTION = "帮我把逾期的代办删了"
ANSWER = "• 开组会（没开）\n• 组会报告\n你说的逾期是指这两条吗？如果是，我可以一起删掉。"
BUS = "9 号车靠近北门约 200 米时会通知你。"


def seed(memory):
    board = memory.board
    meeting = board.save(TaskDraft(title="开组会", due=YESTERDAY, progress="没开"))
    report = board.save(TaskDraft(title="组会报告", due=YESTERDAY + " 15:00", status="doing"))
    board.save(TaskDraft(title="今天交材料", due=str(TODAY)))
    board.save(TaskDraft(title="未定日期"))
    board.save(TaskDraft(title="已完成项目", due=YESTERDAY, status="done"))
    board.save(TaskDraft(title="已取消项目", due=YESTERDAY, status="cancelled"))
    return meeting, report


@pytest.mark.parametrize("reply", ["对", "嗯嗯，就它们", "对，我要删代办"])
def test_bus_then_task_confirmation_uses_previous_display_only(chat, memory, confirm, reply):
    seed(memory)
    chat("北门去汇星楼", {"content": BUS})
    memory.pending_action = PausedTasks((TaskDraft(title="先前的草稿"),))
    confirm.side_effect = [True, True]
    chat(QUESTION, step("list_tasks", purpose="delete"), {"content": ANSWER})
    assert len(memory.focus.items) == 2
    memory.board.save(TaskDraft(title="后来添加的逾期项", due=YESTERDAY))
    answer, requests = chat(reply, step("delete_tasks", targets="shown"))
    messages = requests[0]["messages"]
    assert messages[-3]["content"] == BUS
    assert messages[-2]["role"] == "assistant"
    assert "准备删除" in messages[-2]["content"] and "2 项" in messages[-2]["content"]
    assert messages[-1]["content"] == reply
    assert all(
        word not in str(messages)
        for word in (
            QUESTION,
            "开组会",
            "组会报告",
            "没开",
            "先前的草稿",
            "刚取消",
            "取消的待办预览",
        )
    )
    assert confirm.call_count == 2 and "已取消" in answer
    preview = confirm.call_args.args[0]
    assert preview.startswith("将删除 2 项") and "开组会" in preview and "组会报告" in preview
    assert "后来添加" not in preview and "今天交材料" not in preview
    assert {t.data.title for t in memory.board.tasks()} == {
        "今天交材料",
        "未定日期",
        "后来添加的逾期项",
    }


def test_legacy_lookup_followed_by_no_tool_answer_still_allows_correction(chat, memory, confirm):
    seed(memory)
    confirm.side_effect = [True, True]
    chat("帮我看车", {"content": BUS})
    chat(QUESTION, step("list_tasks"), {"content": ANSWER})
    _, first = chat("对", {"content": "好的，小巴提醒保持不变。"})
    assert "上轮待办查询" in first[0]["messages"][-2]["content"]
    assert memory.focus.interrupted
    answer, requests = chat("对，我要删代办", step("delete_tasks", targets="shown"))
    messages = requests[0]["messages"]
    assert "可引用 2 项" in messages[0]["content"]
    assert "上轮待办查询" in messages[-4]["content"] and messages[-3]["content"] == "对"
    assert messages[-2]["content"] == "好的，小巴提醒保持不变。"
    assert "2 项" in answer and "开组会" in answer and "组会报告" in answer


def test_direct_overdue_has_one_preview_and_can_be_cancelled_and_reopened(chat, memory, confirm):
    seed(memory)
    confirm.side_effect = [False, True]
    chat("帮我看车", {"content": BUS})
    reply, requests = chat(QUESTION, step("delete_tasks", targets="overdue"))
    assert "没有变化" in reply and isinstance(memory.pending_action, PendingDelete)
    assert len(requests) == confirm.call_count == 1
    assert "开组会" not in str(requests)
    preview = confirm.call_args.args[0]
    assert preview.startswith("将删除 2 项") and "开组会" in preview and "组会报告" in preview
    assert all(
        word not in preview for word in ("今天交材料", "未定日期", "已完成项目", "已取消项目")
    )
    memory.board.save(TaskDraft(title="新任务", due=YESTERDAY))
    _, requests = chat("我点错了，再来一次", step("reopen_task_draft"))
    assert "删除 2 项" in requests[0]["messages"][0]["content"]
    assert confirm.call_count == 2 and confirm.call_args.args[0] == preview
    assert {t.data.title for t in memory.board.tasks()} == {"未定日期", "今天交材料", "新任务"}


def test_previous_group_checks_versions_before_any_write(chat, memory, confirm):
    first, second = seed(memory)
    confirm.side_effect = [True]
    chat(QUESTION, step("list_tasks", period="逾期", purpose="delete"), {"content": ANSWER})
    assert "今天交材料" not in confirm.call_args.args[0]
    memory.board.save(second.data.model_copy(update={"due": str(TODAY)}), previous=second)
    reply, _ = chat("照办", step("delete_tasks", targets="shown"))
    assert "未删除" in reply and "失效" in reply and confirm.call_count == 1
    assert memory.board.revisions(first.id) == [first]


def test_no_implicit_action_on_yes_and_no_stale_group_after_topic_change(chat, memory, confirm):
    seed(memory)
    confirm.side_effect = [True]
    chat("你看一下", step("list_tasks", purpose="read"), {"content": ANSWER})
    _, requests = chat("对", {"content": "你希望怎么处理这两项？"})
    assert "准备删除" not in requests[0]["messages"][-2]["content"]
    chat("聊聊计算机视觉", {"content": "我们聊聊图像分类。"})
    assert memory.focus is None
    reply, _ = chat("删掉刚才的", step("delete_tasks", targets="shown"))
    assert "未删除" in reply and len(memory.board.tasks()) == 4 and confirm.call_count == 1


def test_resume_preserves_only_typed_purpose_and_versioned_targets(chat, memory, confirm):
    seed(memory)
    confirm.side_effect = [True, True]
    history = History(memory.board.sessions)
    chat(QUESTION, step("list_tasks", purpose="delete", period="逾期"), {"content": ANSWER})
    epoch = memory.context_epoch()
    saved = history.append(
        None,
        QUESTION,
        ANSWER,
        scope=MAIN,
        epoch=epoch,
        allow_context=False,
        last_query=memory.query_snapshot(epoch),
    )
    memory.resume_chat(saved.id)
    assert not memory.get_messages()
    answer, requests = chat("是这两条", step("delete_tasks", targets="shown"))
    assert "准备删除" in requests[0]["messages"][-2]["content"]
    assert all(text not in str(requests) for text in (QUESTION, "组会报告", "没开"))
    assert "2 项" in answer


def test_topic_delete_does_not_reach_main_or_other_topics(memory, api):
    from app.conversation import create_agent

    sessions = memory.board.sessions
    seed(memory)
    topic = History(sessions).create_topic("论文")
    scoped = MemoryManager(sessions, scope=ChatScope(topic_id=topic.id))
    agent = create_agent(scoped, confirm=pytest.fail, notify=pytest.fail, auto_extract=False)
    api.responses.append(step("delete_tasks", targets="overdue"))
    assert "没有逾期" in agent.chat(QUESTION)
    assert len(memory.board.tasks()) == 4


def test_single_item_followup_does_not_expand_to_the_original_list(chat, memory, confirm):
    seed(memory)
    confirm.side_effect = [True, True]
    chat("我的待办")
    chat(
        "看一下第二项，可能要清理",
        step("list_tasks", position=2, purpose="delete"),
        {"content": "要清理这一条吗？"},
    )
    assert len(memory.focus.items) == 4 and len(memory.focus.displayed) == 1
    target_id, _ = memory.focus.displayed[0]
    answer, requests = chat("可以", step("delete_tasks", targets="shown"))
    assert "本机可定位 1 项" in requests[0]["messages"][-2]["content"]
    assert "1 项" in answer and confirm.call_args.args[0].startswith("将删除 1 项")
    assert memory.board.revisions(target_id)[0].data.status == "cancelled"
    assert len(memory.board.tasks()) == 3


def test_declined_preview_replaces_earlier_delete_intent(chat, memory, confirm):
    seed(memory)
    confirm.side_effect = [True, False]
    chat(QUESTION, step("list_tasks", purpose="delete", period="逾期"), {"content": ANSWER})
    chat("对", step("delete_tasks", targets="shown"))
    assert memory.pending_is_latest and memory.focus.purpose is None
    _, requests = chat("先不处理了", {"content": "好的，待办没有变化。"})
    messages = requests[0]["messages"]
    assert "取消的待办预览" in messages[-2]["content"]
    assert "准备删除" not in str(messages)
    assert memory.focus is None and not memory.pending_is_latest
    assert len(memory.board.tasks()) == 4


def test_update_followup_is_not_a_delete_or_a_paused_draft(chat, memory, confirm):
    meeting, report = seed(memory)
    confirm.side_effect = [True, True]
    chat(
        "先看看有哪些开会的任务，想改下时间",
        step("list_tasks", purpose="update"),
        {"content": "1. 组会报告\n2. 开组会\n要改哪一条？"},
    )
    answer, requests = chat("第一项改到明天", step("save_task", position=1, due="明天"))
    event = requests[0]["messages"][-2]["content"]
    assert "准备修改" in event and "准备删除" not in event and "已更新" in answer
    assert memory.board.revisions(report.id)[0].data.due == str(TODAY + timedelta(days=1))
    assert memory.board.revisions(meeting.id) == [meeting]


def test_extraction_timeout_keeps_task_context_but_cannot_authorize_it(memory, api, confirm):
    from app.conversation import create_agent

    seed(memory)
    memory.sync_context()
    memory.add_turn("看一下小巴", BUS)

    def timeout(*args):
        raise TimeoutError

    agent = create_agent(memory, extract=timeout, confirm=confirm, notify=pytest.fail)
    confirm.side_effect = [True, False]
    api.responses.extend(
        [
            step("list_tasks", purpose="delete"),
            {"content": ANSWER},
            step("delete_tasks", targets="shown"),
        ]
    )
    agent.chat(QUESTION)
    assert "没有变化" in agent.chat("对")
    messages = api.requests[-1]["messages"]
    assert "准备删除" in messages[-2]["content"] and "开组会" not in str(messages)
    assert confirm.call_count == 2 and len(memory.board.tasks()) == 4


def test_explicit_memory_optout_never_sends_a_task_reference_or_prior_exchange(
    chat, memory, confirm
):
    seed(memory)
    confirm.side_effect = [True]
    chat("查一下小巴", {"content": BUS})
    chat(QUESTION, step("list_tasks", purpose="delete"), {"content": ANSWER})
    chat("对", {"content": "你是指这两项吗？"})
    _, requests = chat("不要用历史记录，考虑一下怎么做规划", {"content": "好的。"})
    messages = requests[0]["messages"]
    assert all(x not in str(messages) for x in (BUS, "准备删除", "上轮待办查询", "你是指这两项吗"))
    assert memory.focus is None and confirm.call_count == 1
