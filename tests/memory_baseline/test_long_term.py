"""覆盖升级后的完整归档路径。所有数据均来自独立临时库。"""

from datetime import date
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.conversation import create_agent
from app.db.database import open_database
from app.db.history import History
from app.db.models import ChatTurn, MemoryJob
from app.memory import MemoryManager, SharePolicy
from app.memory.consolidation import consolidate
from app.memory.schemas import LiveExtraction
from app.memory.store import Options
from app.memory.retrieval import bm25


def pin(m, *names, options=Options()):
    store = m.long_term
    picked = [item for item in store.list() if item.value in names]
    assert len(picked) == len(names)
    store.configure(picked, options, expected_epoch=m.context_epoch())


def test_core_version_policy_and_override(tmp_path, api):
    with open_database(tmp_path / "core.db") as db:
        m = MemoryManager(db)
        m.update_profile(name="小遥", major="声音设计")
        m.set_preferences(focus_minutes=47)
        m.set_preferences(only_on=date(2026, 12, 24), focus_minutes=21)
        m.portrait.edit(scene="general", category="interest", value="洞箫", local_only=False)
        pin(m, "声音设计", "47", "洞箫")
        assert m.long_term.core_fields(date(2026, 12, 24), m.context_epoch()) == {"major"}
        assert m.long_term.core_fields(None, m.context_epoch()) == {"major", "focus_minutes"}
        agent = create_agent(m, confirm=pytest.fail, notify=pytest.fail, auto_extract=False)
        api.responses.append({"content": "完成"})
        agent.chat("你好")
        sent = str(api.requests[-1]["messages"])
        assert "声音设计" in sent and "洞箫" in sent and "小遥" not in sent
        assert '"47"' not in sent
        agent.clear_memory()
        api.responses.append({"content": "完成"})
        agent.chat("我的专业是什么？")
        assert str(api.requests[-1]["messages"]).count("声音设计") == 1

        old = m.long_term.list()
        major = next(c for c in m.list_claims() if c.field == "major")
        m.correct(major, "图像处理")
        assert not m.get_messages()
        with pytest.raises(ValueError):
            m.long_term.configure(old, Options(), expected_epoch=m.context_epoch())
        assert "major" not in m.long_term.core_fields(None, m.context_epoch())
        m.set_policy(next(c for c in m.list_claims() if c.field == "major"), SharePolicy.LOCAL)
        with pytest.raises(ValueError):
            pin(m, "图像处理")
        assert not MemoryManager(db, user_id=2).long_term.list()
        assert MemoryManager(db, temporary=True).long_term is None


def test_permission_change_during_prompt_and_revocation(tmp_path, api):
    with open_database(tmp_path / "revocation.db") as db:
        m = MemoryManager(db)
        for value in ("手风琴", "爵士舞"):
            m.portrait.edit(scene="general", category="interest", value=value, local_only=False)
        pin(m, "手风琴")

        def revoke(_):
            pin(m)
            return True

        api.responses.append({"content": "好"})
        agent = create_agent(
            m,
            confirm=revoke,
            notify=lambda _: None,
            extract=lambda *_: LiveExtraction(
                intent="none",
                candidates=[],
                decisions={},
                portrait={"scene": "general", "use": ["interest"]},
            ),
        )
        with pytest.raises(ValueError, match="授权|会话"):
            agent.chat("按我的兴趣规划周末活动。")
        assert not api.requests


def record(db, key, *, question="写程序先给实现", note=None, approve=True, one_off=False):
    m = MemoryManager(db)
    epoch = m.context_epoch()
    signal = dict(
        category="preference",
        value="code_first",
        subject="self",
        basis="request",
        evidence="先给实现",
        repeatable=True,
    )
    if note:
        signal = dict(
            category="interest",
            value=note,
            subject="self",
            basis="explicit",
            evidence=question,
            low_risk=True,
        )
    extraction = LiveExtraction(
        intent="facts" if note else "none",
        decisions={},
        candidates=[],
        portrait={
            "scene": "general" if note else "coding",
            "signals": [signal],
            "one_off": one_off,
        },
    )
    prompts = []
    agent = create_agent(
        m,
        confirm=lambda text: prompts.append(text) or approve,
        notify=lambda _: None,
        extract=lambda *_: extraction,
        archive=True,
        interaction_id=key,
    )
    from unittest.mock import patch

    with patch("app.llm.client.generate_reply", return_value="已回答"):
        reply = agent.chat(question)
    saved = m.archive_turn(
        History(db), None, question, reply, interaction_id=key, epoch=epoch, notify=lambda _: None
    )
    with db() as session:
        assert session.get(ChatTurn, saved.turn_id).answer == saved.final_answer
    return saved, prompts


def test_queued_learning_restart_duplicate_and_deleted_source(api, tmp_path):
    path = tmp_path / "queue.db"
    with open_database(path) as db:
        pin(MemoryManager(db), options=Options(batch_size=1))
        first, _ = record(db, "first")
        second, _ = record(db, "second")
        record(db, "once", question="这一次先给实现", one_off=True)
        assert not MemoryManager(db).portrait.entries()
        with db() as session:
            jobs = session.scalars(select(MemoryJob)).all()
            assert len(jobs) == 2 and all("先给实现" not in r.signals for r in jobs)
    with open_database(path) as db:
        store = MemoryManager(db).portrait
        assert consolidate(db, 2) == 0
        assert consolidate(db) == 1 and store.entries()[0].basis == "pending"
        assert consolidate(db) == 1 and store.entries()[0].basis == "inferred"
        assert consolidate(db) == 0
        assert len(store.sources(store.entries()[0])) == 2
        History(db).delete(first.id)
        assert store.entries()[0].basis == "pending"
        History(db).delete(second.id)
        assert not store.entries()


@pytest.mark.parametrize("action", ["forget", "disable", "turn_off", "delete"])
def test_stale_queue_never_resurrects(api, tmp_path, action):
    with open_database(tmp_path / "stale.db") as db:
        m = MemoryManager(db)
        record(db, "first")
        consolidate(db)
        delayed, _ = record(db, "later")
        if action == "forget":
            m.portrait.forget(m.portrait.entries()[0])
        elif action == "disable":
            m.portrait.set_learning("preference", False)
            m.portrait.set_learning("preference", True)
        elif action == "turn_off":
            pin(m, options=Options(background=False))
            pin(m)
        else:
            History(db).delete(delayed.id)
        assert consolidate(db) == 0
        assert all(item.basis == "pending" for item in m.portrait.entries())


def test_automatic_notes_receipts_and_consent(api, tmp_path):
    with open_database(tmp_path / "notes.db") as db:
        m = MemoryManager(db)
        saved, prompts = record(db, "a", question="平时喜欢木刻版画", note="木刻版画")
        assert not prompts and "已保存" in saved.final_answer
        (entry,) = m.portrait.entries()
        assert m.portrait.original(entry, "a") == "平时喜欢木刻版画"
        pin(m, options=Options(auto_notes=False))
        saved, prompts = record(db, "b", question="平时喜欢水彩画", note="水彩画", approve=False)
        assert len(prompts) == 1 and "已保存" not in saved.final_answer
        assert [i.value for i in m.portrait.entries()] == ["木刻版画"]


def test_fts_fallback_and_chinese_tokens(monkeypatch):
    import sqlite3

    assert bm25("版画", [["水彩"], ["版画"]]) == {1: 1.0}
    fake = Mock()
    fake.execute.side_effect = sqlite3.OperationalError("no such module: fts5")
    monkeypatch.setattr(sqlite3, "connect", lambda *_: fake)
    assert not bm25("版画", [["版画"]])


def test_length_never_masks_the_saved_order(api, tmp_path):
    with open_database(tmp_path / "style.db") as db:
        m = MemoryManager(db)
        for value in ("code_first", "detailed"):
            m.portrait.edit(scene="coding", category="preference", value=value, local_only=False)
        plan = LiveExtraction(
            intent="none",
            candidates=[],
            decisions={},
            portrait={
                "scene": "coding",
                "use": ["preference"],
                "one_off": True,
                "signals": [
                    dict(
                        category="preference",
                        value="concise",
                        basis="exception",
                        subject="self",
                        evidence="短一点",
                    )
                ],
            },
        )
        agent = create_agent(m, extract=lambda *_: plan, confirm=pytest.fail, notify=pytest.fail)
        api.responses.append({"content": "完成"})
        agent.chat("照我的顺序写代码，短一点")
        sent = str(api.requests[-1]["messages"])
        assert "先给实现，再讲解" in sent and "详细解释" not in sent
        assert len(m.portrait.entries()) == 2


def test_unified_edit_source_and_forget(api, tmp_path):
    with open_database(tmp_path / "unified.db") as db:
        m = MemoryManager(db)
        m.update_profile(major="美术")
        record(db, "interest", question="平时喜欢木刻版画", note="木刻版画")
        profile, note = sorted(m.long_term.list(), key=lambda item: item.kind)
        assert m.source_question(note, note.sources[0]) == "平时喜欢木刻版画"
        with pytest.raises(ValueError):
            MemoryManager(db, user_id=2).forget(note)
        m.correct(note, "铜版画")
        m.correct(profile, "设计")
        with pytest.raises(ValueError):
            m.forget(note)
        items = m.long_term.list()
        assert {i.value for i in items} == {"铜版画", "设计"}
        for item in items:
            m.forget(item)
        assert not m.long_term.list()


def test_erasure_before_first_background_pass(api, tmp_path):
    with open_database(tmp_path / "erase.db") as db:
        record(db, "first")
        m = MemoryManager(db)
        m.delete_profile()
        assert consolidate(db) == 0 and not m.long_term.list()
