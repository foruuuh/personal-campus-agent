"""7.2 的真实 SQLite 事务、会话隔离和离线 Agent Loop。"""

import json
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from app.conversation import create_agent
from app.db.database import PROJECT_ROOT, open_database
from app.db.history import INDEPENDENT, MAIN, ChatScope, History
from app.db.tasks import TaskBoard, TaskConflict, TaskDraft, deadline
from app.memory import MemoryManager
from app.memory.tools import MemoryTurn
from app.profile_commands import local_command
from app.task_tools import TaskTurn, task_list
from app.tool_calling import run_with_tools
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

TODAY = date(2026, 12, 15)
PRIVATE = "同学私下说暂时不要公开这条原因"


@pytest.fixture
def sessions(tmp_path):
    with open_database(tmp_path / "tasks.db") as db:
        yield db


def setup(sessions):
    h = History(sessions)
    topic = h.create_topic("论文")
    scope = ChatScope(topic_id=topic.id)
    return h, MemoryManager(sessions, scope=MAIN), MemoryManager(sessions, scope=scope)


def current(memory, question, confirm=lambda _: True, **kw):
    turn = MemoryTurn(memory, today=TODAY, confirm=confirm, notify=pytest.fail, **kw)
    TaskTurn(turn, question)
    return turn


def call(turn, name, **kwargs):
    return json.loads(turn.tools.execute(name, json.dumps(kwargs)).content)


def report(sessions):
    h, main, paper = setup(sessions)
    question = f"周五交报告，增强组还没跑。{PRIVATE}"
    turn = current(paper, question)
    assert (
        call(
            turn,
            "save_task",
            title="实验报告",
            due="周五",
            progress="增强组还没跑",
            evidence="周五交报告",
        )["status"]
        == "saved"
    )
    ref = h.append(
        None,
        question,
        "助手建议：这不能作为证据",
        scope=paper.scope,
        interaction_id=turn.interaction_id,
    )
    return h, main, paper, ref


def test_two_reschedules_reopen_and_original_is_independent(tmp_path):
    path = tmp_path / "week.db"
    with open_database(path) as db:
        h, main, paper, ref = report(db)
        original = paper.board.tasks()[0]
        assert original.data.due == "2026-12-18"
        for manager, day, progress in [
            (main, "下周一", "增强组已完成，报告未写"),
            (paper, "2026-12-23 18:00", "正在整理结果"),
        ]:
            question = f"延期到{day}，{progress}"
            turn = current(manager, question)
            result = call(turn, "list_tasks")
            assert len(result["tasks"]) == 1 and result["tasks"][0]["id"] == original.id
            assert PRIVATE not in str(result)
            change = call(
                turn,
                "save_task",
                task_id=original.id,
                due=day,
                progress=progress,
                status="doing",
                evidence=question,
            )
            assert change["status"] == "saved"
            h.append(
                None if manager == main else ref.id,
                question,
                "回执",
                scope=manager.scope,
                interaction_id=turn.interaction_id,
            )
        assert h.linked_task_count(ref.id) == 1
        assert len(h.list_chats()) == 2
        topic_id = paper.scope.topic_id
    with open_database(path) as db:
        main = TaskBoard(db, 1, MAIN)
        paper = TaskBoard(db, 1, ChatScope(topic_id=topic_id))
        assert paper.tasks() == main.tasks()
        (task,) = main.tasks()
        assert task.id == original.id and task.version == 3 and task.data.progress == "正在整理结果"
        assert [t.data.due for t in main.revisions(task.id)] == [
            "2026-12-23 18:00",
            "2026-12-21",
            "2026-12-18",
        ]
        assert "实验报告" not in task_list(main, TODAY, "本周")
        assert all(not t.allow_context for t in History(db).read(ref.id)[0])
        with db() as session:
            assert not session.execute(text("PRAGMA foreign_key_check")).all()


def test_authorization_precedes_sql_and_no_second_path(sessions):
    _h, main, _paper, _ref = report(sessions)
    with sessions() as db:
        engine = db.get_bind()
    reads = []

    def watch(conn, cursor, statement, *args):
        if (
            "chat_turns.question" in statement
            or "chat_turns.answer" in statement
            or "chat_sessions.title" in statement
        ):
            reads.append(statement)

    event.listen(engine, "before_cursor_execute", watch)
    prompts = []

    def confirm(prompt):
        assert PRIVATE not in prompt
        prompts.append(prompt)
        return len(prompts) == 1

    turn = current(main, "当时为什么改期？", confirm)
    item = call(turn, "list_tasks")["tasks"][0]
    assert "原话" in prompts[0]
    assert call(turn, "read_task_source", task_id=item["id"], version=1) == {"status": "cancelled"}
    assert len(prompts) == 2 and "论文" in prompts[1] and "问答 #" in prompts[1]
    for tool, args in [
        ("task_history", {"task_id": item["id"]}),
        ("list_tasks", {}),
        ("read_task_source", {"task_id": item["id"], "version": 1}),
    ]:
        assert call(turn, tool, **args) == {"status": "cancelled"}
    assert not reads and len(prompts) == 2
    assert not main.allow_context and "未获准" in turn.tools.local_reply
    event.remove(engine, "before_cursor_execute", watch)


def test_original_only_user_question_and_detach_after_delete(sessions):
    h, main, paper, ref = report(sessions)
    prompt = Mock(return_value=True)
    turn = current(main, "当时的原话是什么？", prompt)
    task = paper.board.tasks()[0]
    assert call(turn, "read_task_source", task_id=task.id, version=1)["status"] == "unavailable"
    assert not prompt.called
    assert call(turn, "list_tasks")["status"] == "ok"
    result = call(turn, "read_task_source", task_id=task.id, version=1)
    assert PRIVATE in result["quote"] and "助手建议" not in str(result) and prompt.call_count == 2
    h.delete(ref.id)
    assert not h.linked_task_count(ref.id)
    h.append(None, "会被 SQLite 复用吗", "新回复", scope=paper.scope)
    (t,) = main.board.tasks()
    assert t.data == task.data and t.turn_id is None and t.archived_at
    with pytest.raises(LookupError):
        main.board.read_source(task, pytest.fail, for_model=True)


def test_scope_and_owner_are_not_model_arguments(sessions):
    h, main, paper, ref = report(sessions)
    t = main.board.tasks()[0]
    other = h.create_topic("课程")
    other_board = TaskBoard(sessions, 1, ChatScope(topic_id=other.id))
    for board in (other_board, TaskBoard(sessions, 2, MAIN)):
        assert not board.tasks() and not board.revisions(t.id)
        with pytest.raises(LookupError):
            board.read_source(t, pytest.fail, for_model=True)
        with pytest.raises(ValueError):
            board.save(t.data, previous=t)
    with pytest.raises(ValueError):
        History(sessions, owner_id=2).append(None, "问题", "回答", scope=paper.scope)
    with pytest.raises(LookupError):
        h.append(ref.id, "问题", "回答", scope=MAIN)
    assert not History(sessions, owner_id=2).linked_task_count(ref.id)
    turn = current(paper, "查任务", pytest.fail)
    assert "error" in call(turn, "list_tasks", owner_id=2)
    assert "error" in call(turn, "read_task_source", task_id=t.id, version=1, chat_id=ref.id)
    assert call(turn, "list_tasks", topic="课程")["tasks"] == []
    for m in (MemoryManager(sessions), MemoryManager(sessions, temporary=True, scope=MAIN)):
        assert not m.board
        assert "请在主聊天" in local_command(m, "/tasks", today=TODAY, confirm=pytest.fail)


def test_idempotency_stale_preview_and_invalid_data(sessions):
    _h, main, paper = setup(sessions)
    data = TaskDraft(title="报告", topic_id=paper.scope.topic_id, dependency="反馈")
    t = paper.board.save(data, interaction_id="same")
    assert paper.board.save(data, interaction_id="same") == t
    changed = TaskDraft(title="报告", topic_id=paper.scope.topic_id, progress="第一版完成")
    with pytest.raises(TaskConflict):
        main.board.save(changed, interaction_id="same")
    with pytest.raises(TaskConflict):
        main.board.save(data)
    main.board.save(changed, previous=t)
    with pytest.raises(TaskConflict):
        paper.board.save(data, previous=t)
    assert paper.board.tasks()[0].data == changed
    turn = current(main, "延期到明天", pytest.fail)
    assert call(turn, "save_task", due="明天")["status"] == "invalid"
    assert (
        call(turn, "save_task", title="错误", due="2026-02-30", evidence="延期")["status"]
        == "invalid"
    )
    with pytest.raises(ValueError):
        TaskDraft(title="换行\n伪造")


def test_save_task_can_use_previous_turn_but_still_requires_confirmation(sessions):
    _, main, _ = setup(sessions)
    main.add_turn("周五提交报告", "需要帮你添加待办吗？")
    refuse = Mock(return_value=False)
    first = current(main, "好的", refuse)
    result = call(first, "save_task", title="报告", due="周五", evidence="周五提交报告")
    assert result["status"] == "cancelled" and not main.board.tasks()
    assert refuse.call_count == 1 and "报告" in refuse.call_args.args[0]
    existing = main.board.save(TaskDraft(title="报告"))
    approvals = Mock(return_value=True)
    second = current(main, "就按上面说的改吧", approvals)
    assert call(second, "save_task", task_id=existing.id, due="周五")["status"] == "saved"
    assert approvals.call_count == 1 and main.board.tasks()[0].data.due == "2026-12-18"


def test_main_creates_in_topic_then_topic_completes(sessions):
    _h, main, paper = setup(sessions)
    turn = current(main, "记下论文专题的初稿任务，明天交")
    assert (
        call(
            turn, "save_task", topic="论文", title="初稿", due="明天", evidence="初稿任务，明天交"
        )["status"]
        == "saved"
    )
    (task,) = paper.board.tasks()
    assert task.data.due == "2026-12-16"
    assert "初稿" in task_list(main.board, TODAY, "本周")
    assert "初稿" not in task_list(main.board, TODAY, "今天")
    second = current(paper, "初稿已交")
    call(second, "list_tasks")
    assert (
        call(second, "save_task", task_id=task.id, status="done", evidence="初稿已交")["status"]
        == "saved"
    )
    assert not main.board.tasks()
    assert main.board.tasks(include_closed=True)[0].data.status == "done"
    assert len(paper.board.revisions(task.id)) == 2


@pytest.mark.parametrize(
    "when,expected",
    [
        ("周五", "2026-12-18"),
        ("下周一", "2026-12-21"),
        ("明天 18:00", "2026-12-16 18:00"),
        ("2026-12-30", "2026-12-30"),
        ("", None),
    ],
)
def test_no_invented_times(when, expected):
    assert deadline(when, TODAY) == expected


def test_main_singleton_old_chat_and_topic_assignment(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "0004")
    from app.db.database import database_engine

    engine = database_engine(path)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO chat_sessions VALUES('old',1,'以前',CURRENT_TIMESTAMP)"))
        conn.execute(
            text(
                "INSERT INTO chat_turns(session_id,question,answer,created_at) VALUES('old','原问','原答',CURRENT_TIMESTAMP)"
            )
        )
    engine.dispose()
    with open_database(path) as db:
        h = History(db)
        assert h.list_chats()[0].scope == INDEPENDENT
        topic = h.create_topic("论文")
        h.assign_topic("old", topic.id)
        assert h.list_chats()[0].scope.topic_id == topic.id
        assert h.read("old")[0][0].allow_context
        main = h.append(None, "主问", "主答", scope=MAIN)
        assert not h.append(main.id, "问", "答").scope.independent
        with pytest.raises(IntegrityError):
            h.append(None, "另一个主聊天", "答", scope=MAIN)
        with pytest.raises(ValueError):
            h.assign_topic(main.id, topic.id)
        with pytest.raises(ValueError):
            h.create_topic("论文")
        h.delete(main.id)
        assert h.append(None, "新主聊天", "答", scope=MAIN).scope == MAIN
    command.check(config)


def test_quick_list_offline_and_no_private_replay(sessions, monkeypatch):
    _h, main, _paper, _ref = report(sessions)
    model = Mock(side_effect=AssertionError("不应请求模型"))
    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=model))
    agent = create_agent(main, confirm=pytest.fail, notify=pytest.fail, extract=pytest.fail)
    answer = agent.chat("我有哪些任务？")
    assert "实验报告" in answer and PRIVATE not in answer
    assert not main.get_messages() and not main.allow_context and not model.called


@pytest.mark.parametrize("consent", [True, False])
def test_full_loop_one_use_consent_and_restart(sessions, monkeypatch, consent):
    h, main, paper, _ref = report(sessions)
    t = paper.board.tasks()[0]

    def request(messages, tool_choice):
        if messages[-1]["role"] == "user":
            name, params = "list_tasks", {}
        elif messages[-1]["tool_call_id"] == "list_tasks":
            assert PRIVATE not in str(messages)
            name, params = "read_task_source", {"task_id": t.id, "version": t.version}
        else:
            assert consent and PRIVATE in messages[-1]["content"]
            return {"content": PRIVATE}
        return {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": name,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(params)},
                }
            ],
        }

    def generate(context, *, tools):
        return run_with_tools(context, request, tools=tools)

    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=generate))
    approvals = iter([True, consent])
    agent = create_agent(
        main, confirm=lambda _: next(approvals), notify=pytest.fail, auto_extract=False
    )
    q = "当时老师怎么说的？"
    answer = agent.chat(q)
    assert (PRIVATE in answer) == consent
    assert not main.allow_context and not main.get_messages()
    chat = h.append(None, q, answer, scope=MAIN, allow_context=main.allow_context)
    reopened = MemoryManager(sessions, scope=MAIN)
    reopened.restore_turns(h.read(chat.id)[0])
    assert not reopened.get_messages()


def test_decline_save_and_old_preview_cannot_overwrite(sessions):
    _, main, paper, _ = report(sessions)
    task = main.board.tasks()[0]
    choices = iter([True, False])
    t = current(main, "报告推迟到明天", lambda _: next(choices))
    call(t, "list_tasks")
    write = {"task_id": task.id, "due": "明天", "evidence": "报告推迟到明天"}
    assert call(t, "save_task", **write)["status"] == "cancelled"
    assert call(t, "save_task", **write)["status"] == "cancelled"
    assert main.board.tasks() == [task]

    def edit_elsewhere(prompt):
        if prompt.startswith("将保存任务"):
            paper.board.save(
                TaskDraft(**{**task.data.model_dump(), "progress": "已交给导师"}), previous=task
            )
        return True

    pending = current(main, "报告推迟到明天", edit_elsewhere)
    call(pending, "list_tasks")
    call(pending, "save_task", **write)
    assert "重新核对" in pending.tools.local_reply
    (latest,) = main.board.tasks()
    assert latest.version == 2 and latest.data.progress == "已交给导师"
    assert latest.data.due == task.data.due


def test_committed_task_survives_interrupted_answer(sessions, monkeypatch):
    h, main, _ = setup(sessions)

    def interrupt(context, *, tools):
        tools.execute(
            "save_task", json.dumps({"evidence": "记下周五交作业", "title": "作业", "due": "周五"})
        )
        raise InterruptedError

    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=interrupt))
    notices = []
    agent = create_agent(main, confirm=lambda _: True, notify=notices.append, auto_extract=False)
    with pytest.raises(InterruptedError):
        agent.chat("记下周五交作业")
    assert len(notices) == 1 and "本机已添加任务" in notices[0]
    (task,) = main.board.tasks()
    assert task.turn_id is None and task.data.title == "作业"
    assert not main.turn_count and not h.list_chats()


def test_approval_for_original_is_rechecked_after_dialog(sessions):
    h, main, _, ref = report(sessions)
    (task,) = main.board.tasks()

    def remove(_):
        h.delete(ref.id)
        return True

    with pytest.raises(LookupError):
        main.board.read_source(task, remove, for_model=True)
    assert main.board.tasks()[0].turn_id is None


def test_downgrade_does_not_make_task_answers_public(tmp_path, monkeypatch):
    path = tmp_path / "upgrade.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    with open_database(path) as db:
        h, _, _, ref = report(db)
        h.append(ref.id, "普通问题", "普通回答")
    command.downgrade(config, "0004")
    command.upgrade(config, "head")
    command.check(config)
    with open_database(path) as db:
        h = History(db)
        assert h.list_chats()[0].scope.independent
        turns, _ = h.read(ref.id)
        assert len(turns) == 2
        m = MemoryManager(db)
        m.restore_turns(turns)
        assert [x["content"] for x in m.get_messages()] == ["普通问题", "普通回答"]
        with db() as session:
            assert session.scalar(text("PRAGMA integrity_check")) == "ok"
            assert not session.execute(text("PRAGMA foreign_key_check")).all()


def test_saved_task_receipt_and_version_are_local(sessions):
    _, memory, _ = setup(sessions)
    question = "记下任务给实验室交材料"
    turn = current(memory, question)
    result = turn.tools.execute(
        "save_task", json.dumps({"title": "给实验室交材料", "evidence": question})
    )
    (saved,) = memory.board.tasks()
    assert result.terminate and result.status == "saved"
    assert json.loads(result.content) == {"status": "saved"}
    assert result.details.items == ((saved.id, saved.version),)
    assert "给实验室交材料" in result.local_reply
    assert result.local_reply == turn.tools.local_reply
    assert turn.tools.execute("list_tasks", "{}").status == "cancelled"
