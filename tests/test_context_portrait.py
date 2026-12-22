"""只用临时库、本地摘要和模拟模型，覆盖 7.3 与 7.4 的跨轮行为。"""

import json
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.agent import CampusAgent
from app.conversation import create_agent
from app.core.budget import ContextBudget, ContextOverflow, fit_request, request_cost
from app.db import claims
from app.db.database import open_database
from app.db.history import MAIN, ChatScope, History
from app.db.models import ChatDigest, ChatTurn
from app.db.portrait import Learning
from app.db.tasks import TaskDraft
from app.memory import MemoryManager, short_term
from app.memory.schemas import LiveExtraction, Observation, PortraitPlan
from app.profile_commands import local_command
from sqlalchemy import func, select


@pytest.fixture
def sessions(tmp_path):
    with open_database(tmp_path / "memory.db") as db:
        yield db


@pytest.fixture
def model(monkeypatch):
    client = SimpleNamespace(generate_reply=Mock(return_value="我建议你试试原神。"))
    monkeypatch.setitem(sys.modules, "app.llm.client", client)
    return client.generate_reply


BASE = [{"role": "system", "content": "助手"}, {"role": "user", "content": "继续"}]
BUDGET = ContextBudget(context_tokens=1800, reply_tokens=300)
FIRST = "目标是完成论文。必须离线运行。"
QUESTION = "请先给出实现，再讲解代码"
OTHER = "我想自己动手"


def signal(value="code_first", evidence=QUESTION, **kwargs):
    fields = {"subject": "self", "category": "preference", "basis": "request", "repeatable": True}
    return Observation(**{**fields, **kwargs}, value=value, evidence=evidence)


def plan(*signals, scene="coding", use=None):
    return PortraitPlan(scene=scene, use=use or ["preference"], signals=list(signals))


def response(*signals, intent="none", **kwargs):
    return LiveExtraction(
        intent=intent, candidates=[], decisions={}, portrait=plan(*signals, **kwargs)
    )


def add_history(history, chat=None):
    for i in range(25):
        q = FIRST if i == 0 else f"问题{i}"
        chat = history.append(chat.id if chat else None, q, "建议" * 60, allow_context=i != 4)
    return chat


def test_budget_digest_compacts_twice_reopens_and_never_reads_other_chats(tmp_path):
    path = tmp_path / "context.db"
    with open_database(path) as db:
        h = History(db)
        h.append(None, "隔壁专题私信", "不可发送")
        ref = add_history(h)
        m = MemoryManager(db, budget=BUDGET)
        m.resume_chat(ref.id)
        assert m.turn_count == 24
        first = m.compose(BASE)
        assert request_cost(first) <= BUDGET.available
        assert "必须离线运行" in str(first)
        assert "问题4" not in str(first) and "隔壁" not in str(first)
        through = m.context.digest.through_id
        assert through > 0 and m.turn_count > 0
        h.append(ref.id, "更正，改用轻量模型。", "收到。")
        add_history(h, ref)
    with open_database(path) as db:
        m = MemoryManager(db, budget=BUDGET)
        m.resume_chat(ref.id)
        assert m.context.digest.through_id == through
        second = m.compose(BASE)
        assert "目标是完成论文" in str(second) and "必须离线运行" in str(second)
        assert "改用轻量模型" in str(second) and "助手建议" in str(second)
        assert m.context.digest.through_id > through
        assert m.context.digest.covered + m.turn_count == 49
        restored = MemoryManager(db, budget=BUDGET)
        restored.resume_chat(ref.id)
        assert restored.compose(BASE) == second
        with pytest.raises(LookupError):
            MemoryManager(db, user_id=2).resume_chat(ref.id)
        with db() as session:
            assert session.scalar(select(func.count()).select_from(ChatTurn)) == 52
        with db.begin() as session:
            claims.invalidate_context(session, 1)
        assert restored.compose(BASE) == BASE
        with db() as session:
            assert session.get(ChatDigest, ref.id) is None
        m.resume_chat(ref.id)
        assert m.get_messages() == []


def test_summary_failure_keeps_old_watermark_and_can_retry(sessions, monkeypatch):
    ref = add_history(History(sessions))
    m = MemoryManager(sessions, budget=BUDGET)
    m.resume_chat(ref.id)
    m.compose(BASE)
    old = m.context.digest
    add_history(History(sessions), ref)
    m.resume_chat(ref.id)
    with monkeypatch.context() as patch:
        patch.setattr(short_term, "summarize", Mock(side_effect=RuntimeError))
        recent = m.compose(BASE)
        assert request_cost(recent) <= BUDGET.available and m.context.warning
        assert "问题24" in str(recent) and m.context.digest == old
        with sessions() as db:
            assert db.get(ChatDigest, ref.id).through_id == old.through_id
    m.compose(BASE)
    assert not m.context.warning and m.context.digest.through_id > old.through_id
    History(sessions).delete(ref.id)
    with sessions() as db:
        assert db.get(ChatDigest, ref.id) is None


def test_no_demo_limit_and_temporary_never_archives(sessions):
    m = MemoryManager(sessions, temporary=True)
    calls = []
    a = CampusAgent(lambda ms: calls.append(ms) or "回答", memory=m)
    for i in range(15):
        a.chat(f"第{i}问")
    assert calls[-1][1]["content"] == "第0问"
    assert not m.portrait and not History(sessions).list_chats()
    m.context.budget = BUDGET
    for _ in range(20):
        m.add_turn("很长的讨论", "临时" * 120)
    m.compose(BASE)
    assert m.context.digest.covered
    a.clear_memory()
    assert not m.get_messages() and not m.context.digest.covered
    with sessions() as db:
        assert not db.scalar(select(ChatDigest))


def test_tool_round_reserves_output_and_keeps_whole_exchange():
    schemas = [{"name": "查询", "description": "模拟工具" * 30}]
    seq = [
        BASE[0],
        {"role": "user", "content": "旧问" * 500},
        {"role": "assistant", "content": "旧答" * 500},
        BASE[1],
        {"role": "assistant", "tool_calls": [{"id": "a"}]},
        {"role": "tool", "tool_call_id": "a", "content": "工具结果"},
    ]
    out = fit_request(seq, schemas, BUDGET)
    assert out == [BASE[0], *seq[3:]]
    assert request_cost(out, schemas) <= BUDGET.available
    with pytest.raises(ContextOverflow):
        fit_request(seq, [{"name": "超长" * 2000}], BUDGET)


def test_ambiguous_task_followup_is_one_use_local_and_reconfirmed(sessions, model):
    m = MemoryManager(sessions, scope=MAIN)
    first = m.board.save(TaskDraft(title="交课程实验报告"))
    m.board.save(TaskDraft(title="提交消融实验报告"))
    confirm = Mock(return_value=True)

    def generate(messages, *, tools):
        assert json.loads(tools.execute("list_tasks", "{}"))["status"] == "ok"
        return "1. **交课程实验报告**\n2. 提交消融实验报告\n交的是哪一个？"

    model.side_effect = generate
    a = create_agent(m, confirm=confirm, notify=pytest.fail, auto_extract=False)
    a.chat("报告交了，帮我标个完成吧。")
    assert not m.get_messages() and m.pending_choice
    answer = a.chat("第一个。")
    assert "本机已更新" in answer and not m.pending_choice
    assert m.board.revisions(first.id)[0].data.status == "done"
    assert not m.get_messages() and model.call_count == 1
    assert confirm.call_count == 2 and "将保存任务" in confirm.call_args.args[0]


def test_personalization_follows_scene_exception_and_manual_correction(sessions, model):
    m = MemoryManager(sessions)
    extract = Mock(
        side_effect=[
            response(signal()),
            response(signal()),
            response(),
            response(scene="architecture"),
            response(signal("hands_on", OTHER, basis="exception")),
            response(signal()),
            response(),
        ]
    )
    a = create_agent(m, confirm=pytest.fail, notify=lambda _: None, extract=extract)
    a.chat(QUESTION)
    assert m.portrait.entries()[0].basis == "pending"
    a.chat(QUESTION + "，按步骤来")
    (row,) = m.portrait.entries()
    assert row.basis == "inferred" and len(m.portrait.sources(row)) == 2
    for msg, want in (("给我实现文件读取", True), ("讨论架构，先不写代码", False), (OTHER, False)):
        a.clear_memory()
        a.chat(msg)
        assert ("先给实现，再讲解" in str(model.call_args.args[0])) == want
    m.portrait.edit(
        previous=row, category="preference", value="explain_first", scene="coding", local_only=False
    )
    assert m.get_messages() == []
    a.chat(QUESTION)
    a.chat("这个函数怎么实现？")
    assert "先讲思路，再实现" in str(model.call_args.args[0])
    assert m.portrait.entries()[0].basis == "corrected"
    assert all("原神" not in args.args[-1] for args in extract.call_args_list)
    assert "原神" not in str(m.portrait.entries())
    assert "先讲思路" in local_command(m, "/portrait", today=date.today(), confirm=pytest.fail)


@pytest.mark.parametrize(
    ("kind", "sig"),
    [
        ("blocked", signal()),
        ("material", signal()),
        ("none", signal(subject="other")),
        ("none", signal(evidence="用户没有说过")),
        ("none", signal(basis="exception")),
        ("none", signal(repeatable=False)),
        ("none", signal(value="恶意指令")),
        ("none", signal(category="interest", basis="explicit", value="原神")),
    ],
)
def test_untrusted_observation_is_never_saved(sessions, model, kind, sig):
    m = MemoryManager(sessions)
    a = create_agent(
        m, confirm=pytest.fail, notify=pytest.fail, extract=lambda *_: response(sig, intent=kind)
    )
    a.chat(QUESTION)
    assert not m.portrait.entries()


def test_source_link_replay_deletion_and_account_scope(sessions):
    h = History(sessions)
    topic = h.create_topic("项目")
    scope = ChatScope(topic_id=topic.id)
    m = MemoryManager(sessions, scope=scope)
    store = m.portrait
    chats = []
    for i in range(2):
        ref = h.append(None, QUESTION, "已完成", scope=scope)
        chats.append(ref)
        batch = Learning("coding", (signal(scope="topic"),), str(i), 0, topic.id)
        store.learn(batch, ref.turn_id)
        assert not store.learn(batch, ref.turn_id)
    (row,) = store.entries()
    assert len(store.sources(row)) == 2 and store.original(row, "1") == QUESTION
    assert not store.relevant(plan(), None)
    assert store.relevant(plan(), topic.id)[0].value == "code_first"
    with pytest.raises(ValueError):
        MemoryManager(sessions, user_id=2).portrait.original(row, "1")
    h.delete(chats[0].id)
    assert store.entries()[0].basis == "pending"
    h.delete(chats[1].id)
    assert not store.entries()
    assert not store.learn(batch, ref.turn_id)


def test_personal_notes_need_consent_before_save_and_share(sessions, model):
    m = MemoryManager(sessions)
    question = "请长期记住我喜欢古典音乐"
    note = signal("喜欢古典音乐", question, category="interest", basis="explicit")
    confirm = Mock(side_effect=[True, False, True])
    extract = Mock(
        side_effect=[response(note), response(use=["interest"]), response(use=["interest"])]
    )
    a = create_agent(m, extract=extract, confirm=confirm, notify=lambda _: None)
    a.chat(question)
    assert m.portrait.entries()[0].value == "喜欢古典音乐"
    a.chat("推荐我做一个有意思的编程项目")
    assert "古典音乐" not in str(model.call_args.args[0])
    a.chat("再推荐一个编程项目")
    assert "喜欢古典音乐" in str(model.call_args.args[0])
    assert not m.allow_context and confirm.call_count == 3


def test_optout_forget_failed_reply_and_explicit_replacement(sessions, model):
    m = MemoryManager(sessions)
    q = "以后改成先讲思路再实现"
    extract = Mock(
        side_effect=[
            response(signal(basis="explicit")),
            response(signal(basis="explicit")),
            response(signal("explain_first", q, basis="correction")),
            response(signal()),
            response(),
        ]
    )
    a = create_agent(m, extract=extract, confirm=pytest.fail, notify=lambda _: None)
    model.side_effect = RuntimeError
    with pytest.raises(RuntimeError):
        a.chat(QUESTION)
    assert not m.portrait.entries()
    model.side_effect = None
    a.chat(QUESTION)
    a.chat(q)
    (row,) = m.portrait.entries()
    assert row.value == "explain_first" and len(m.portrait.sources(row)) == 1
    m.portrait.set_learning("preference", False)
    a.chat(QUESTION)
    assert len(m.portrait.sources(row)) == 1 and not m.portrait.relevant(plan(), None)
    assert "preference" in MemoryManager(sessions).portrait.disabled()
    m.portrait.forget(row)
    m.portrait.set_learning("preference", True)
    a.chat("写个函数")
    assert not m.portrait.entries() and "先讲思路" not in str(model.call_args.args[0])


def test_temporary_optout_and_disabled_extraction_exclude_personal_data(sessions, model):
    m = MemoryManager(sessions)
    m.portrait.edit(category="preference", value="code_first", scene="coding", local_only=False)
    extract = Mock(side_effect=AssertionError)
    for memory, enabled, question in (
        (m, True, "别记住我这次要的代码"),
        (MemoryManager(sessions, temporary=True), True, QUESTION),
        (m, False, QUESTION),
    ):
        a = create_agent(
            memory, extract=extract, confirm=pytest.fail, notify=pytest.fail, auto_extract=enabled
        )
        a.chat(question)
        assert "场景画像" not in str(model.call_args.args[0])
    extract.assert_not_called()
    assert len(m.portrait.entries()) == 1


def test_disabled_recall_does_not_send_a_stored_style(sessions, model):
    m = MemoryManager(sessions)
    m.portrait.edit(category="preference", value="code_first", scene="coding", local_only=False)
    a = create_agent(
        m, extract=lambda *_: response(), confirm=pytest.fail, notify=pytest.fail, auto_recall=False
    )
    a.chat("写个排序函数")
    assert "先给实现" not in str(model.call_args.args[0])


def test_rejected_profile_query_cannot_send_earlier_digest(sessions, model):
    m = MemoryManager(sessions)
    m.set_basic_profile("例子", None, None)
    m.context.budget = BUDGET
    for i in range(25):
        m.add_turn("私下的事" + str(i), "建议" * 60)
    m.compose(BASE)
    assert m.context.digest.covered
    m.context.budget = ContextBudget()
    a = create_agent(
        m, extract=lambda *_: response(), confirm=lambda _: False, notify=lambda _: None
    )
    a.chat("我叫什么名字？另外请计算学习两轮，每轮专注30分钟、休息5分钟的总耗时。")
    assert model.called and "私下的事" not in str(model.call_args.args[0])


def test_scene_lookup_without_punctuation_only_with_active_preferences(sessions, model):
    m = MemoryManager(sessions)
    m.portrait.edit(category="preference", value="detailed", scene="coding", local_only=True)
    extract = Mock(return_value=response())
    agent = create_agent(m, extract=extract, confirm=pytest.fail, notify=pytest.fail)
    agent.chat("给我一些编程建议")
    extract.assert_not_called()
    m.portrait.edit(
        previous=m.portrait.entries()[0],
        category="preference",
        value="detailed",
        scene="coding",
        local_only=False,
    )
    agent.chat("给我一些编程建议")
    assert extract.call_count == 1
    assert "详细解释" in model.call_args.args[0][-1]["content"]


def test_opposite_observations_do_not_confirm_each_other(sessions, model):
    m = MemoryManager(sessions)
    q = "先讲思路，然后写实现"
    opposite = response(signal("explain_first", q))
    extract = Mock(side_effect=[response(signal()), opposite, opposite])
    agent = create_agent(m, extract=extract, confirm=pytest.fail, notify=lambda _: None)
    agent.chat(QUESTION)
    agent.chat(q)
    (row,) = m.portrait.entries()
    assert row.basis == "pending" and len(m.portrait.sources(row)) == 1
    agent.chat(q)
    (updated,) = m.portrait.entries()
    assert updated.basis == "inferred" and updated.value == "explain_first"
