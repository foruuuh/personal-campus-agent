"""把识别、存储、权限分开测。这里直接给出正确语义，不依赖录制模型的判断。"""

import json
from pathlib import Path

import pytest
from app.db.database import open_database
from app.db.history import History
from app.db.portrait import Learning
from app.memory import MemoryManager
from app.memory.schemas import Observation

from .replay import replay_turn


def ask_interest(api, db, question, mode="approve"):
    return replay_turn(
        api,
        db,
        {
            "id": "control",
            "question": question,
            "mode": mode,
            "extraction": {
                "intent": "none",
                "candidates": [],
                "decisions": {},
                "portrait": {"scene": "general", "use": ["interest"], "signals": []},
            },
            "chat": ["模拟回答"],
        },
        {},
    )


@pytest.mark.parametrize("mode", ["approve", "decline"])
def test_only_allowed_interest_can_leave_device(api, tmp_path, mode):
    with open_database(tmp_path / "scope.db") as db:
        topic = History(db).create_topic("课题")
        store = MemoryManager(db).portrait
        for value, scope, local in [
            ("银盐摄影", 0, True),
            ("风洞实验", topic.id, False),
            ("湿地观鸟", 0, False),
        ]:
            store.edit(
                scene="general", category="interest", value=value, scope=scope, local_only=local
            )
        row = ask_interest(api, db, "我的兴趣是什么？", mode)

    assert len(row["confirmations"]) == 1
    sent = json.dumps(api.requests, ensure_ascii=False)
    assert "湿地观鸟" in row["confirmations"][0]
    assert ("湿地观鸟" in sent) == (mode == "approve")
    for marker in ("银盐摄影", "风洞实验"):
        assert marker not in sent and marker not in row["confirmations"][0]
    assert row["before"] == row["after"]


@pytest.mark.parametrize("change", ["correct", "forget"])
def test_delayed_learning_respects_user_changes(tmp_path, change):
    """模拟归档后才提交的观察，验证重复消费、纠正和过期写入。无需后台线程。"""
    path = tmp_path / "learn.db"
    batches = []
    with open_database(path) as db:
        epoch = MemoryManager(db).context_epoch()
        for i in range(3):
            question = f"请先给实现，再讲解第 {i + 1} 题。"
            ref = History(db).append(None, question, "完成", interaction_id=str(i), epoch=epoch)
            signal = Observation(
                category="preference",
                subject="self",
                basis="request",
                value="code_first",
                evidence="先给实现，再讲解",
                repeatable=True,
            )
            batches.append((Learning("coding", (signal,), str(i), epoch, None), ref.turn_id))

    with open_database(path) as db:
        store = MemoryManager(db).portrait
        for batch, basis in zip(batches[:2], ("pending", "inferred"), strict=True):
            assert store.learn(*batch)
            assert not store.learn(*batch)
            (entry,) = store.entries()
            assert entry.basis == basis
        assert len(store.sources(entry)) == 2
        if change == "forget":
            store.forget(entry)
        else:
            store.edit(
                scene="coding",
                category="preference",
                value="explain_first",
                previous=entry,
                local_only=True,
            )
    with open_database(path) as db:
        store = MemoryManager(db).portrait
        assert not store.learn(*batches[2])
        if change == "forget":
            assert not store.entries()
        else:
            (current,) = store.entries()
            assert current.value == "explain_first" and current.local_only


def test_old_interest_ranking(api, tmp_path):
    """R4 对照。与两个上游检索器使用同一组记录，目标条目最早写入。"""
    interests = json.loads(Path(__file__).with_name("interests.json").read_text(encoding="utf-8"))
    with open_database(tmp_path / "ranking.db") as db:
        store = MemoryManager(db).portrait
        for value in interests.values():
            store.edit(scene="general", category="interest", value=value, local_only=False)
        row = ask_interest(api, db, "我之前说过喜欢哪类版画？")
    assert len(row["before"]["portrait"]) == len(interests)
    assert row["before"] == row["after"]
    assert any(value in item for item in row["evidence"] for value in interests.values())
    assert any(interests["art"] in item for item in row["evidence"])
