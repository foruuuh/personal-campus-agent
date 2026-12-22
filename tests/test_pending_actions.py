"""9.1 待办工具回归。每个测试都从独立 SQLite 数据库开始。"""

import json
from datetime import date
from unittest.mock import Mock

import pytest
from app.conversation import create_agent
from app.db.claims import invalidate_context
from app.db.database import open_database
from app.db.history import MAIN, ChatScope, History
from app.db.tasks import TaskDraft
from app.memory import MemoryManager
from app.memory.tools import MemoryTurn
from app.task_tools import TaskTurn
from app.working_memory import PausedTasks, PendingDelete, PendingSave, PendingSelection

TODAY = date(2026, 12, 23)


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "tasks.db") as sessions:
        m = MemoryManager(sessions, scope=MAIN)
        m.sync_context()
        yield m


def start(m, confirm=pytest.fail, *, day=TODAY, review=None):
    turn = MemoryTurn(m, today=day, confirm=confirm, notify=pytest.fail)
    TaskTurn(turn, "测试", review)
    return turn.tools


def invoke(tools, name, **args):
    return tools.execute(name, json.dumps(args, ensure_ascii=False))


def request(name, **args):
    return {
        "tool_calls": [
            {
                "id": "call",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
        ]
    }


@pytest.mark.parametrize("create", [False, True])
def test_reopen_save_without_reinterpreting_relative_date(memory, create):
    board = memory.board
    if not create:
        board.save(TaskDraft(title="周报"))
    target = {"title": "周报"} if create else {"target_title": "周报"}
    confirm = Mock(side_effect=[False, False, True])
    r = invoke(start(memory, confirm), "save_task", **target, due="明天 18:30", priority="high")
    assert r.terminate and isinstance(memory.pending_action, PendingSave)
    for expected in ("cancelled", "saved"):
        tools = start(memory, confirm, day=date(2027, 1, 1))
        assert invoke(tools, "reopen_task_draft").status == expected
    assert not memory.pending_action and "reopen_task_draft" not in start(memory)
    assert confirm.call_count == 3 and len({c.args[0] for c in confirm.call_args_list}) == 1
    (item,) = board.tasks()
    assert item.data.due == "2026-12-24 18:30" and item.data.priority == "high"
    assert item.version == (1 if create else 2)


def test_reopen_delete_after_detour_does_not_share_or_reselect(memory, api):
    board = memory.board
    for title in ["月度周报", "还图书馆的书", "保留项"]:
        board.save(TaskDraft(title=title, progress="私下进展"))
    confirm = Mock(side_effect=[False, True])
    agent = create_agent(memory, confirm=confirm, notify=pytest.fail, auto_extract=False)
    api.responses.extend(
        [
            request("delete_tasks", targets=[{"target_title": "周报"}, {"target_title": "还书"}]),
            {"content": "晴天"},
            request("reopen_task_draft"),
        ]
    )
    assert "没有变化" in agent.chat("把周报和还书都删掉")
    assert isinstance(memory.pending_action, PendingDelete)
    assert agent.chat("换个话题，给我一个词") == "晴天"
    board.save(TaskDraft(title="另外一份周报"))
    answer = agent.chat("刚才按错了，继续吧")
    assert "2 项" in answer and not memory.pending_action
    assert {t.data.title for t in board.tasks()} == {"保留项", "另外一份周报"}
    assert confirm.call_count == 2 and confirm.call_args_list[0] == confirm.call_args_list[1]
    assert "私下进展" not in str(api.requests) and "月度周报" not in str(api.requests[-1])


@pytest.mark.parametrize("action", ["edit", "delete", "clarify"])
def test_any_stale_record_stops_the_whole_preview(memory, action):
    board = memory.board
    a = board.save(TaskDraft(title="物理实验"))
    b = board.save(TaskDraft(title="化学实验"))
    tools = start(memory, lambda _: False)
    if action == "edit":
        invoke(tools, "save_task", task_id=b.id, priority="low")
    else:
        targets = (
            [{"task_id": a.id}, {"task_id": b.id}]
            if action == "delete"
            else [{"target_title": "实验"}]
        )
        invoke(tools, "delete_tasks", targets=targets)
    changed = board.save(b.data.model_copy(update={"progress": "手动更新"}), previous=b)
    if action == "clarify":
        result = invoke(start(memory), "resolve_task_target", target_title="物理")
    else:
        result = invoke(start(memory), "reopen_task_draft")
    assert result.terminate and "失效" in result.local_reply
    assert not memory.pending_action and board.revisions(a.id) == [a]
    assert board.revisions(b.id) == [changed, b]


@pytest.mark.parametrize("reset", ["clear", "scope", "epoch", "resume"])
def test_pending_delete_bound_to_session_and_permission_epoch(memory, reset):
    db = memory.board.sessions
    history = History(db)
    a = memory.board.save(TaskDraft(title="不跨会话"))
    invoke(start(memory, lambda _: False), "delete_tasks", targets=[{"task_id": a.id}])
    assert memory.pending_action and memory.query_snapshot(memory.context_epoch()) is None
    if reset == "clear":
        memory.clear_short_term()
    elif reset == "scope":
        memory.bind_scope(ChatScope(topic_id=history.create_topic("切换").id))
    elif reset == "epoch":
        with db.begin() as session:
            invalidate_context(session, 1)
    else:
        memory.resume_chat(history.append(None, "问", "答", scope=MAIN).id)
    assert "reopen_task_draft" not in start(memory) and not memory.pending_action


def test_ambiguity_keeps_unambiguous_targets_private(memory, api):
    board = memory.board
    for title in ["物理实验", "化学实验", "归还设备"]:
        board.save(TaskDraft(title=title))
    confirm = Mock(return_value=True)
    agent = create_agent(memory, confirm=confirm, notify=pytest.fail, auto_extract=False)
    api.responses.extend(
        [
            request(
                "delete_tasks", targets=[{"target_title": "归还设备"}, {"target_title": "实验"}]
            ),
            request("resolve_task_target", target_title="物理"),
        ]
    )
    answer = agent.chat("把实验和归还设备一起删掉")
    assert "物理实验" in answer and "化学实验" in answer and not confirm.called
    assert isinstance(memory.pending_action, PendingSelection)
    answer = agent.chat("物理那份")
    assert "2 项" in answer and confirm.call_count == 1
    assert "化学实验" not in str(api.requests[-1]) and "删除" in str(
        api.requests[-1]["messages"][-2]
    )
    assert [t.data.title for t in board.tasks()] == ["化学实验"]


def test_ambiguous_update_keeps_every_field_and_handles_multiple_rounds(memory):
    for title in ("数学报告", "物理报告"):
        memory.board.save(TaskDraft(title=title))
    invoke(
        start(memory),
        "save_task",
        target_title="报告",
        due="明天",
        priority="high",
        progress="已检查",
    )
    assert invoke(start(memory), "resolve_task_target", target_title="英文").terminate
    assert memory.pending_choice
    confirm = Mock(return_value=True)
    result = invoke(
        start(memory, confirm, day=date(2027, 1, 1)), "resolve_task_target", target_title="数学"
    )
    assert result.status == "saved" and confirm.call_count == 1 and not memory.pending_action
    item = next(t for t in memory.board.tasks() if t.data.title == "数学报告")
    assert (item.data.due, item.data.priority, item.data.progress) == (
        "2026-12-24",
        "high",
        "已检查",
    )


def test_working_list_keeps_order_and_latest_target_separate(memory, api):
    board = memory.board
    first = board.save(TaskDraft(title="组会报告", due="2026-12-24"))
    second = board.save(TaskDraft(title="奖学金", due="2026-12-25"))
    confirm = Mock(return_value=True)
    agent = create_agent(memory, confirm=confirm, notify=pytest.fail, auto_extract=False)
    api.responses.extend(
        [
            request("save_task", position=2, due="今天"),
            request("save_task", target_title="组会", priority="high"),
            request("save_task", recent=True, status="doing"),
            request("save_task", position=2, priority="low"),
        ]
    )
    agent.chat("我的待办")
    agent.chat("第二件改到今天")
    assert memory.focus.items == ((first.id, 1), (second.id, 2))
    assert memory.focus.last_changed == (second.id, 2)
    assert "已选第" not in str(api.requests[-1]["messages"])
    agent.chat("组会调为高优先级")
    agent.chat("它已经在做了")
    agent.chat("第二件调低")
    assert memory.focus.items == ((first.id, 3), (second.id, 3))
    assert board.revisions(first.id)[0].data.status == "doing"
    assert board.revisions(second.id)[0].data.priority == "low" and confirm.call_count == 4
    assert all(c.args[0].startswith("将保存任务") for c in confirm.call_args_list)


def test_lookup_avoids_read_permission_but_analysis_still_needs_consent(memory, api):
    board = memory.board
    a = board.save(TaskDraft(title="组会报告", due="2026-12-24"))
    board.save(TaskDraft(title="奖学金", due="2026-12-25"))
    confirm = Mock(side_effect=[True, True, False])
    agent = create_agent(memory, confirm=confirm, notify=pytest.fail, auto_extract=False)
    api.responses.extend(
        [
            request("list_tasks", purpose="locate", title="奖学金"),
            request("save_task", target_title="奖学金", priority="high"),
            request("list_tasks", mode="shown", title="组会", purpose="read"),
            {"content": "组会报告"},
            request("list_tasks", mode="shown", purpose="read"),
        ]
    )
    agent.chat("我的待办")
    agent.chat("奖学金优先级调高")
    assert confirm.call_count == 1 and confirm.call_args.args[0].startswith("将保存任务")
    assert "组会报告" not in str(api.requests[1])
    assert agent.chat("看看组会") == "组会报告"
    assert "组会报告" in confirm.call_args.args[0] and "奖学金" not in confirm.call_args.args[0]
    assert memory.focus.items == ((a.id, 1),)
    assert "未获授权" in agent.chat("具体呢") and confirm.call_count == 3


def test_proposal_does_not_overwrite_identical_paused_card_or_create_duplicates(memory):
    tasks = [{"title": "交论文"}]
    review = Mock(return_value=None)
    invoke(start(memory, review=review), "propose_tasks", tasks=tasks)
    pending = memory.pending_action
    assert isinstance(pending, PausedTasks)
    invoke(start(memory, review=review), "propose_tasks", tasks=tasks)
    assert review.call_args.args[0].paused is pending
    memory.clear_short_term()
    memory.board.save(TaskDraft(title="交论文"))
    result = invoke(start(memory, review=pytest.fail), "propose_tasks", tasks=tasks)
    assert result.status == "exists" and not result.terminate and not memory.pending_action
