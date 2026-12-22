"""跨轮真实工具和 SQLite。只替换模型，不绕开工具参数校验、授权和 Agent Loop。"""

import json
import sys
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.campus.szu import NoticeDetail, NoticePreview
from app.conversation import create_agent
from app.db.claims import invalidate_context
from app.db.database import open_database
from app.db.history import MAIN, ChatScope, History
from app.db.models import ChatSession
from app.db.tasks import TaskDraft
from app.memory import MemoryManager
from app.profile_commands import local_command
from app.tool_calling import run_with_tools

TODAY = date.today()
LIST = "list_tasks"
SEARCH = "search_szu_notices"


@pytest.fixture
def db(tmp_path):
    with open_database(tmp_path / "local.db") as sessions:
        yield sessions


@pytest.fixture
def memory(db):
    return MemoryManager(db, scope=MAIN)


@pytest.fixture
def ask(monkeypatch):
    def chat(
        memory, question, name=None, *, answer="完成", confirm=pytest.fail, refresher=None, **args
    ):
        requests = []

        def request(messages, tool_choice):
            requests.append(messages.copy())
            if name and len(requests) == 1:
                return {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "query",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
            if isinstance(answer, Exception):
                raise answer
            return {"content": answer}

        def generate(messages, *, tools):
            return run_with_tools(messages, request, tools=tools)

        monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=generate))
        agent = create_agent(
            memory,
            confirm=confirm,
            notify=pytest.fail,
            auto_extract=False,
            refresh_notices=refresher,
        )
        return agent.chat(question), requests

    return chat


def notice(key, title, days=0, category="学生工作"):
    return NoticePreview(
        notice_id=str(key), title=title, category=category, listed_on=TODAY - timedelta(days=days)
    )


def sync(memory, *items):
    memory.inbox.sync(
        SimpleNamespace(
            get_latest=lambda **kw: list(items),
            get_notices=lambda name: [i for i in items if i.category == name],
        )
    )


def test_task_follow_up_rechecks_only_shown_tasks_and_never_replays_details(memory, ask):
    task = memory.board.save(TaskDraft(title="开组会", due=str(TODAY), progress="内部汇报"))
    memory.board.save(TaskDraft(title="下月实验", due=str(TODAY + timedelta(days=10))))
    approve = Mock(return_value=True)
    question = "帮我看看本周任务"
    ask(memory, question, LIST, period="本周", confirm=approve, answer="只有开组会")
    assert "下月实验" not in approve.call_args.args[0]
    assert not memory.get_messages()
    memory.board.save(task.data.model_copy(update={"progress": "需要准备材料"}), previous=task)
    memory.board.save(TaskDraft(title="新增作业", due=str(TODAY)))
    _, calls = ask(memory, "哪个最紧急？", LIST, mode="shown", confirm=approve, answer="开组会")
    prompt = str(calls[0])
    assert "刚刚查过任务" in prompt and "时间范围为本周" in prompt
    assert calls[0][-1]["content"] == "哪个最紧急？"
    assert not any(x in prompt for x in (question, "开组会", "内部汇报", "新增作业"))
    assert approve.call_count == 2
    result = json.loads(calls[1][-1]["content"])
    assert result["changed"] and [t["progress"] for t in result["tasks"]] == ["需要准备材料"]
    assert memory.focus.items == ((task.id, 2),)
    assert not memory.allow_context and not memory.get_messages()


def test_local_list_denied_and_unrelated_questions(memory, ask):
    memory.board.save(TaskDraft(title="保密的任务", due=str(TODAY)))
    _, calls = ask(memory, "本周有什么任务")
    assert not calls
    deny = Mock(return_value=False)
    reply, calls = ask(memory, "哪个最紧急？", LIST, mode="shown", confirm=deny)
    assert "未获授权" in reply and len(calls) == deny.call_count == 1
    assert "刚刚查过任务" in str(calls[0]) and "保密的任务" not in str(calls)
    assert memory.focus is None
    _, calls = ask(memory, "讲讲二叉树")
    assert "上一轮操作" not in str(calls)
    ask(memory, "我的待办")
    ask(memory, "我们换个话题，什么是反向传播？")
    assert memory.focus is None
    _, calls = ask(memory, "能简短些吗？")
    assert "上一轮操作" not in str(calls) and "反向传播" in str(calls)


def test_model_order_not_sql_order_and_out_of_range_stops_locally(memory, ask):
    memory.board.save(TaskDraft(title="线代作业", due=str(TODAY)))
    memory.board.save(TaskDraft(title="阅读文献", due=str(TODAY + timedelta(days=2))))
    yes = Mock(return_value=True)
    ask(
        memory,
        "帮我倒序列出任务",
        LIST,
        answer="线代作业更早到期。\n1. 阅读文献\n2. 线代作业",
        confirm=yes,
    )
    _, calls = ask(memory, "第二个呢", LIST, position=2, confirm=yes, answer="线代作业")
    assert "线代作业" in calls[1][-1]["content"] and "阅读文献" not in str(calls)
    _, calls = ask(memory, "换回第一项", LIST, position=1, confirm=yes, answer="阅读文献")
    assert "阅读文献" in calls[1][-1]["content"] and "线代作业" not in str(calls)
    reply, calls = ask(memory, "第十项", LIST, position=10)
    assert len(calls) == 1 and "无法定位" in reply


def test_unclear_numbering_never_falls_back_to_sql_order(memory, ask):
    memory.board.save(TaskDraft(title="准备讲义"))
    memory.board.save(TaskDraft(title="练习口语"))
    ask(memory, "看看待办", LIST, answer="1. 准备讲义\n2. 另一项", confirm=lambda _: True)
    reply, calls = ask(memory, "第一个呢", LIST, position=1)
    assert len(calls) == 1 and "无法定位" in reply


def test_notice_refine_and_position_after_sync_with_local_body(memory, ask):
    sync(
        memory,
        notice(1, "AI私有讲座"),
        notice(2, "奖学金甲"),
        notice(3, "奖学金乙"),
        notice(4, "旧奖学金", 10),
        notice(5, "其他栏目奖学金", category="学术讲座"),
    )
    memory.inbox.read_notice(
        2,
        client=SimpleNamespace(
            get_detail=lambda _: NoticeDetail(notice_id="2", body="仅在本机阅读的虚构正文")
        ),
    )
    memory.inbox.mark_read(2, read=False)
    refresh = Mock(return_value="已同步")
    answer, _ = ask(
        memory,
        "有没有和ai相关的公文最近",
        SEARCH,
        period="近七天",
        keyword="AI私有",
        category="学工",
        unread_only=True,
        refresher=refresh,
        refresh=True,
    )
    assert "AI私有讲座" in answer
    answer, calls = ask(
        memory, "和奖学金相关的呢", SEARCH, mode="refine", keyword="奖学金", refresher=refresh
    )
    assert "刚刚查过深圳大学公文通" in str(calls[0]) and "近七天" in str(calls[0])
    assert "AI私有" not in str(calls) and "旧奖学金" not in answer and "其他栏目" not in answer
    assert answer.index("奖学金乙") < answer.index("奖学金甲")
    assert memory.focus.filters.unread_only and refresh.call_count == 1
    sync(memory, notice(9, "新插入的奖学金"))
    unread = memory.inbox.unread_count()
    answer, calls = ask(memory, "第二条具体说了什么？", SEARCH, position=2)
    assert "奖学金甲" in answer and "虚构正文" in answer and "奖学金乙" not in answer
    assert len(calls) == 2 and "奖学金甲" not in str(calls) and "虚构正文" not in str(calls)
    assert memory.inbox.unread_count() == unread
    answer, calls = ask(memory, "第一条呢", SEARCH, position=1)
    assert "奖学金乙" in answer and "未缓存" in answer and "虚构正文" not in str(calls)
    assert not memory.get_messages()


def test_notice_authorization_does_not_persist_or_reapply_on_refine(memory, ask):
    sync(memory, notice(1, "内部讲座"), notice(2, "申请报名"))
    memory.inbox.mark_read(2)
    confirm = Mock(return_value=True)
    ask(
        memory,
        "分析未读讲座",
        SEARCH,
        keyword="讲座",
        unread_only=True,
        analyze=True,
        confirm=confirm,
        answer="内部讲座",
    )
    reply, calls = ask(
        memory, "包括已读，不限关键词", SEARCH, mode="refine", keyword="", unread_only=False
    )
    assert "申请报名" in reply and "内部讲座" in reply and "内部讲座" not in str(calls)
    assert confirm.call_count == 1 and len(calls) == 2
    reply, calls = ask(
        memory, "分析刚才的", SEARCH, mode="shown", analyze=True, confirm=lambda _: False
    )
    assert "已取消共享" in reply and len(calls) == 1 and memory.focus is None


@pytest.mark.parametrize("reset", ["clear", "topic", "permission", "local"])
def test_scope_changes_cannot_reuse_previous_references(db, memory, ask, reset):
    ask(memory, "我的任务")
    assert memory.focus
    if reset == "clear":
        memory.clear_short_term()
    elif reset == "local":
        local_command(memory, "/notices", today=TODAY, confirm=pytest.fail)
    elif reset == "topic":
        memory.bind_scope(ChatScope(topic_id=History(db).create_topic("课程").id))
    else:
        with db.begin() as session:
            invalidate_context(session, 1)
    reply, calls = ask(memory, "继续", LIST, mode="refine")
    assert "没有可延续" in reply and "上一轮操作" not in str(calls)


def test_failed_query_does_not_publish_unseen_results(memory, ask):
    memory.board.save(TaskDraft(title="不应泄露"))
    with pytest.raises(InterruptedError):
        ask(memory, "帮我安排任务", LIST, confirm=lambda _: True, answer=InterruptedError())
    assert memory.focus is None and not memory.get_messages()


def test_desktop_restore_query_metadata_only_and_clear_on_next_chat(db, memory, monkeypatch):
    pytest.importorskip("PySide6")
    from app.desktop.runtime import TurnWorker

    h = History(db)
    memory.board.save(TaskDraft(title="闭门讨论", due=str(TODAY)))
    worker = TurnWorker(memory, "本周有什么任务", recall=True, extract=False, history=h)
    worker.run()
    assert not worker.failed and worker.saved
    cid = worker.saved.id
    with db() as session:
        snapshot = session.get(ChatSession, cid).last_query
        assert "闭门讨论" not in snapshot and "list_tasks" in snapshot
    other = MemoryManager(db)
    other.resume_chat(cid)
    assert other.focus is None
    reopened = MemoryManager(db, scope=MAIN)
    reopened.resume_chat(cid)
    assert (
        reopened.focus and reopened.focus.filters.period == "本周" and not reopened.get_messages()
    )
    model = Mock(return_value="今天学算法")
    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=model))
    second = TurnWorker(reopened, "换个话题", recall=True, extract=False, history=h, chat_id=cid)
    second.run()
    assert second.saved and "刚刚查过任务" in str(model.call_args.args[0])
    reopened.resume_chat(cid)
    assert reopened.focus is None and reopened.turn_count == 1
