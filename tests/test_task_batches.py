"""待办提议、一次性确认、版本与来源。只使用临时 SQLite。"""

import json
from datetime import date
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from app.conversation import create_agent
from app.db.claims import invalidate_context
from app.db.database import PROJECT_ROOT, database_engine, open_database
from app.db.history import MAIN, ChatScope, History
from app.db.tasks import TaskBoard, TaskConflict, TaskDraft
from app.memory import MemoryManager
from app.memory.tools import MemoryTurn
from app.task_tools import TaskTurn
from sqlalchemy import text

TODAY = date(2026, 12, 22)
QUESTION = "记下周四提交材料，周三下午三点组会报告"
ARGS = {
    "tasks": [
        {"title": "材料提交", "due": "周四", "priority": "high"},
        {"title": "组会报告", "due": "周三 15:00"},
    ],
}


@pytest.fixture
def sessions(tmp_path):
    with open_database(tmp_path / "review.db") as db:
        yield db


def tool(memory, callback, args=ARGS):
    memory.sync_context()
    turn = MemoryTurn(memory, today=TODAY, confirm=pytest.fail, notify=pytest.fail)
    TaskTurn(turn, QUESTION, callback)
    result = turn.tools.execute("propose_tasks", json.dumps(args))
    return turn, result


def test_batch_records_shared_source_and_independent_versions(sessions):
    h = History(sessions)
    topic = h.create_topic("研究")
    scope = ChatScope(topic_id=topic.id)
    m = MemoryManager(sessions, scope=scope)
    reviews = []

    def review(request):
        assert not m.board.tasks() and request.topic == "研究"
        reviews.append(request)
        return request.drafts

    turn, result = tool(m, review)
    assert result.terminate and result.status == "saved"
    assert len(reviews) == 1 and not m.allow_context and "报告" not in result.content
    assert "材料提交" in result.local_reply and "高优先级" in result.local_reply
    assert turn.tools.execute("propose_tasks", json.dumps(ARGS)).status == "cancelled"
    assert len(m.board.tasks()) == 2
    selected = reviews[0].drafts
    saved = m.board.add_confirmed(selected, interaction_id=turn.interaction_id, epoch=turn.epoch)
    assert result.details.items == tuple((t.id, 1) for t in saved)
    with pytest.raises(TaskConflict):
        m.board.add_confirmed(selected[:1], interaction_id=turn.interaction_id, epoch=turn.epoch)
    ref = h.append(
        None, QUESTION, result.local_reply, scope=scope, interaction_id=turn.interaction_id
    )
    assert h.linked_task_count(ref.id) == 2 and not h.read(ref.id)[0][0].allow_context
    early, late = TaskBoard(sessions, 1, MAIN).tasks()
    assert early.data.due == "2026-12-23 15:00" and late.data.due == "2026-12-24"
    assert early.data.priority == "medium" and late.data.priority == "high"
    assert early.turn_id == late.turn_id == ref.turn_id
    for task in (early, late):
        assert m.board.read_source(task, lambda _: True, for_model=False) == QUESTION
    m.board.save(early.data.model_copy(update={"priority": "low"}), previous=early)
    assert [r.data.priority for r in m.board.revisions(early.id)] == ["low", "medium"]
    assert len(m.board.revisions(late.id)) == 1
    h.delete(ref.id)
    assert not h.linked_task_count(ref.id)
    assert all(t.turn_id is None for t in m.board.tasks())


@pytest.mark.parametrize("action", ["cancel", "scope", "epoch", "conflict"])
def test_review_rollback_and_recheck(sessions, action):
    memory = MemoryManager(sessions, scope=MAIN)

    def review(request):
        if action == "cancel":
            return None
        if action == "scope":
            memory.clear_short_term()
        if action == "epoch":
            with sessions.begin() as db:
                invalidate_context(db, 1)
        if action == "conflict":
            memory.board.save(request.drafts[1])
        return request.drafts

    turn, result = tool(memory, review)
    assert result.terminate and result.status != "saved" and not turn.working.pending
    expected = ["组会报告"] if action == "conflict" else []
    assert [t.data.title for t in memory.board.tasks()] == expected


def test_proposal_schema_and_scope_are_local(sessions):
    m = MemoryManager(sessions, scope=MAIN)
    review = Mock(side_effect=pytest.fail)
    for args in (
        {**ARGS, "confirmed": True},
        {**ARGS, "tasks": []},
        {**ARGS, "tasks": [{"title": "无效", "due": "2026-02-30"}]},
        {**ARGS, "tasks": [{"title": "测试", "priority": "urgent"}]},
        {**ARGS, "tasks": [{"title": "测试", "topic_id": 2}]},
        {**ARGS, "topic": "未知专题"},
    ):
        _, result = tool(m, review, args)
        assert result.status != "saved"
    h = History(sessions)
    topic = h.create_topic("课设")
    other = h.create_topic("比赛")
    scoped = MemoryManager(sessions, scope=ChatScope(topic_id=topic.id))
    _, result = tool(scoped, review, {**ARGS, "topic": other.name})
    assert result.status == "wrong_topic"
    assert not m.board.tasks() and not review.called
    regular = MemoryTurn(m, today=TODAY, confirm=pytest.fail, notify=pytest.fail)
    TaskTurn(regular, QUESTION)
    assert "propose_tasks" not in regular.tools


def test_batch_has_one_destination_and_at_most_twenty_items(sessions):
    topic = History(sessions).create_topic("毕业论文")
    memory = MemoryManager(sessions, scope=MAIN)
    drafts = tuple(TaskDraft(title=f"材料 {i}") for i in range(21))
    board = memory.board
    epoch = memory.context_epoch()
    for invalid in (drafts, (drafts[0], TaskDraft(title="查重", topic_id=topic.id))):
        with pytest.raises(TaskConflict):
            board.add_confirmed(invalid, interaction_id="batch", epoch=epoch)
        assert not board.tasks()
    saved = board.add_confirmed(drafts[:20], interaction_id="batch", epoch=epoch)
    assert tuple(task.data for task in saved) == drafts[:20]


@pytest.mark.parametrize("approved", [True, False])
def test_delete_batch_one_local_confirmation_without_sharing_list(sessions, api, approved):
    memory = MemoryManager(sessions, scope=MAIN)
    board = memory.board
    topic = History(sessions).create_topic("实验室")
    a = board.save(TaskDraft(title="组会报告", progress="本机进展", topic_id=topic.id))
    b = board.save(TaskDraft(title="提交材料"))
    keep = board.save(TaskDraft(title="不相关的待办"))
    confirm = Mock(return_value=approved)
    agent = create_agent(memory, confirm=confirm, notify=pytest.fail, auto_extract=False)
    args = {"targets": [{"target_title": "组会"}, {"target_title": "提交材料"}]}
    api.responses.append(
        {
            "tool_calls": [
                {
                    "id": "remove",
                    "type": "function",
                    "function": {"name": "delete_tasks", "arguments": json.dumps(args)},
                }
            ]
        }
    )
    answer = agent.chat("把组会和提交材料两项从待办里删了吧")
    assert confirm.call_count == 1 and len(api.requests) == 1
    prompt = confirm.call_args.args[0]
    assert prompt.startswith("将删除 2") and "组会报告" in prompt and "提交材料" in prompt
    assert "本机进展" not in str(api.requests) and "不相关的待办" not in prompt
    assert not memory.get_messages()
    if approved:
        assert "已取消" in answer and board.tasks() == [keep]
        for item in (a, b):
            latest, original = board.revisions(item.id)
            assert latest.data.status == "cancelled" and original == item
        removed = board.revisions(a.id)[0]
        board.save(a.data, previous=removed)
        assert {t.id for t in board.tasks()} == {a.id, keep.id}
    else:
        assert "没有变化" in answer and len(board.tasks()) == 3
        assert board.revisions(a.id) == [a] and board.revisions(b.id) == [b]


def test_delete_by_position_and_reject_stale_or_ambiguous_target(sessions):
    from app.task_tools import task_list

    memory = MemoryManager(sessions, scope=MAIN)
    board = memory.board
    former = board.save(TaskDraft(title="论文汇报", due="2026-12-23"))
    later = board.save(TaskDraft(title="课程汇报", due="2026-12-24"))
    memory.sync_context()
    query = MemoryTurn(memory, today=TODAY, confirm=pytest.fail, notify=pytest.fail)
    task_list(board, TODAY, working=query.working)
    memory.focus = query.working.pending
    board.save(TaskDraft(title="新插入的事项", due="2026-12-22"))
    board.save(former.data.model_copy(update={"progress": "更新过"}), previous=former)
    for target in ({"target_title": "汇报"}, {"position": 1}, {"task_id": 9999}, {}):
        turn = MemoryTurn(memory, today=TODAY, confirm=pytest.fail, notify=pytest.fail)
        TaskTurn(turn, "删除待办")
        result = turn.tools.execute("delete_tasks", json.dumps({"targets": [target]}))
        assert result.status == "cancelled" and len(board.tasks()) == 3
    confirm = Mock(return_value=True)
    turn = MemoryTurn(memory, today=TODAY, confirm=confirm, notify=pytest.fail)
    TaskTurn(turn, "删掉第二个")
    assert turn.tools.execute("delete_tasks", '{"targets":[{"position":2}]}').status == "saved"
    assert confirm.call_count == 1 and board.revisions(later.id)[0].data.status == "cancelled"


def test_delete_stale_batch_rolls_back_and_cannot_cross_topic(sessions):
    topic = History(sessions).create_topic("课程")
    board = TaskBoard(sessions, 1, MAIN)
    first = board.save(TaskDraft(title="课程报告", topic_id=topic.id))
    second = board.save(TaskDraft(title="主聊天任务"))
    limited = MemoryManager(sessions, scope=ChatScope(topic_id=topic.id))
    turn = MemoryTurn(limited, today=TODAY, confirm=pytest.fail, notify=pytest.fail)
    TaskTurn(turn, "删除任务")
    args = json.dumps({"targets": [{"task_id": first.id}, {"task_id": second.id}]})
    assert turn.tools.execute("delete_tasks", args).status == "cancelled"

    def concurrent_edit(prompt):
        board.save(second.data.model_copy(update={"title": "改名"}), previous=second)
        return True

    main = MemoryManager(sessions, scope=MAIN)
    turn = MemoryTurn(main, today=TODAY, confirm=concurrent_edit, notify=pytest.fail)
    TaskTurn(turn, "删除这两项")
    assert turn.tools.execute("delete_tasks", args).status == "cancelled"
    assert board.revisions(first.id) == [first] and len(board.tasks()) == 2


def test_update_and_cancel_by_title_each_need_one_confirmation(sessions):
    memory = MemoryManager(sessions, scope=MAIN)
    item = memory.board.save(TaskDraft(title="课设汇报"))
    confirm = Mock(return_value=True)
    for question, patch in [
        ("课设汇报延到明天", {"due": "明天"}),
        ("删除课设汇报", {"status": "cancelled"}),
    ]:
        turn = MemoryTurn(memory, today=TODAY, confirm=confirm, notify=pytest.fail)
        TaskTurn(turn, question)
        args = json.dumps({"target_title": "课设汇报", **patch})
        assert turn.tools.execute("save_task", args).status == "saved"
    assert confirm.call_count == 2
    latest, previous, _ = memory.board.revisions(item.id)
    assert previous.data.due == "2026-12-23" and latest.data.status == "cancelled"


def test_card_tool_schema_and_local_edits_do_not_leak_to_next_request(sessions, api):
    memory = MemoryManager(sessions, scope=MAIN)
    agent = create_agent(
        memory,
        confirm=pytest.fail,
        notify=pytest.fail,
        auto_extract=False,
        review_tasks=lambda card: (card.drafts[1].model_copy(update={"title": "私下改的标题"}),),
    )
    api.responses.append(
        {
            "tool_calls": [
                {
                    "id": "proposal",
                    "type": "function",
                    "function": {"name": "propose_tasks", "arguments": json.dumps(ARGS)},
                }
            ]
        }
    )
    reply = agent.chat(QUESTION)
    assert "私下改的标题" in reply and "材料提交" not in reply
    (request,) = api.requests
    schemas = {t["function"]["name"]: t["function"]["parameters"] for t in request["tools"]}
    assert schemas["propose_tasks"]["properties"]["tasks"]["maxItems"] == 20
    for name in ("save_task", "propose_tasks"):
        assert "evidence" not in schemas[name]["properties"]
    assert "reopen_task_draft" not in schemas
    api.responses.append({"content": "你好"})
    agent.chat("你好")
    assert len(api.requests) == 2 and "私下改的标题" not in str(api.requests)


def test_reopen_draft_rechecks_duplicates_and_keeps_local_edits_private(sessions, api):
    memory = MemoryManager(sessions, scope=MAIN)
    review = Mock(return_value=None)
    agent = create_agent(
        memory, confirm=pytest.fail, notify=pytest.fail, auto_extract=False, review_tasks=review
    )

    def request(name, **params):
        return {
            "tool_calls": [
                {
                    "id": "review",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(params)},
                }
            ]
        }

    api.responses.extend(
        [
            request("propose_tasks", evidence="先前讨论的事项", **ARGS),
            {"content": "好的"},
            request("reopen_task_draft"),
        ]
    )
    assert "暂未添加" in agent.chat("就按刚才说的办吧")
    first = review.call_args.args[0]
    assert first.paused is None and not memory.board.tasks()
    assert not memory.get_messages() and memory.query_snapshot(memory.context_epoch()) is None
    assert agent.chat("先聊点别的") == "好的"
    assert review.call_count == 1
    memory.board.save(first.drafts[0])
    review.side_effect = lambda card: (card.drafts[1],)
    answer = agent.chat("刚才手滑了，接着来")
    restored = review.call_args.args[0]
    assert restored.paused and restored.drafts == first.drafts
    assert "材料提交" in restored.existing
    assert "组会报告" in answer and len(memory.board.tasks()) == 2
    assert not memory.paused_tasks and review.call_count == 2
    assert len(api.requests) == 3
    last = api.requests[-1]
    assert "reopen_task_draft" in last["messages"][0]["content"]
    assert "组会报告" not in str(last) and "材料提交" not in str(last)


@pytest.mark.parametrize("action", ["clear", "switch", "invalidate", "resume"])
def test_draft_does_not_outlive_context(sessions, action):
    memory = MemoryManager(sessions, scope=MAIN)
    tool(memory, lambda card: None)
    assert memory.paused_tasks
    if action == "clear":
        memory.clear_short_term()
    elif action == "switch":
        memory.bind_scope(ChatScope(topic_id=History(sessions).create_topic("论文").id))
    elif action == "invalidate":
        with sessions.begin() as db:
            invalidate_context(db, 1)
    else:
        ref = History(sessions).append(None, "问题", "回答", scope=MAIN)
        memory.resume_chat(ref.id)
    turn = MemoryTurn(memory, today=TODAY, confirm=pytest.fail, notify=pytest.fail)
    TaskTurn(turn, "刚才那张卡片", pytest.fail)
    assert "reopen_task_draft" not in turn.tools and memory.paused_tasks is None
    assert not memory.board.tasks()


def test_legacy_tasks_migrate_in_place_and_default_priority(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "0010")
    engine = database_engine(path)
    with engine.begin() as db:
        db.execute(text("INSERT INTO tasks(id,owner_id,version,open_title) VALUES(1,1,1,'原任务')"))
        db.execute(
            text("""INSERT INTO task_revisions
            (task_id,version,title,status,progress,dependency,origin,interaction_id,created_at)
            VALUES (1,1,'原任务','todo','原进展','','manual','old',CURRENT_TIMESTAMP)""")
        )
    engine.dispose()
    with open_database(path) as db:
        board = TaskBoard(db, 1, MAIN)
        (old,) = board.tasks()
        assert old.data == TaskDraft(title="原任务", progress="原进展")
        m = MemoryManager(db, scope=MAIN)
        tool(m, lambda card: card.drafts)
    with open_database(path) as db:
        assert {t.data.title: t.data.priority for t in TaskBoard(db, 1, MAIN).tasks()} == {
            "原任务": "medium",
            "组会报告": "medium",
            "材料提交": "high",
        }
        with db() as session:
            assert not session.execute(text("PRAGMA foreign_key_check")).all()
    command.check(config)
