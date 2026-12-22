"""7.1 全部使用临时库。来源、授权和展示操作无需配置模型。"""

import json
from datetime import date, time
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from app.db.claims import SharePolicy, StaleClaim
from app.db.database import PROJECT_ROOT, open_database
from app.db.history import History
from app.db.models import MemoryClaimRow, MemoryRevision, MemorySource
from app.memory import MemoryManager
from app.memory.tools import MemoryTurn
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

TODAY = date(2026, 12, 15)


@pytest.fixture
def sessions(tmp_path):
    with open_database(tmp_path / "claims.db") as factory:
        yield factory


def one(memory, key, day=None):
    return next(c for c in memory.list_claims() if c.field == key and c.only_on == day)


def turn(memory, approve=lambda _: True, **kwargs):
    return MemoryTurn(memory, today=TODAY, confirm=approve, notify=lambda _: None, **kwargs)


def save_name(current, name="小北"):
    return current.tools.execute("propose_profile_update", json.dumps({"name": name})).status


def count(db, table):
    return db.scalar(select(func.count()).select_from(table))


def test_one_source_per_turn_and_independent_field_lifecycle(sessions):
    m = MemoryManager(sessions)
    current = turn(m)
    assert save_name(current) == "saved"
    current.tools.execute(
        "propose_preference_update", '{"scope":"长期","focus_minutes":45,"break_minutes":0}'
    )
    assert len(m.list_claims()) == 3
    for c in m.list_claims():
        assert c.version == 1 and c.policy == SharePolicy.ASK
        assert len(c.evidence) == 1 and c.evidence[0].id == current.interaction_id
        assert c.evidence[0].role == "user" and c.evidence[0].turn_id is None
    h = History(sessions)
    question = "我叫小北，专注 45 分钟，不休息。"
    chat = h.append(None, question, "助手自己的建议", interaction_id=current.interaction_id)
    c = one(m, "focus_minutes")
    assert c.evidence[0].session_id == chat.id
    assert h.linked_claim_count(chat.id) == 3
    assert History(sessions, owner_id=2).linked_claim_count(chat.id) == 0
    assert m.source_question(c, current.interaction_id) == question
    assert m.source_question(c, uuid4().hex) is None
    assert "小北" not in repr(m.list_claims())
    m.forget(c)
    assert m.get_preferences().focus_minutes is None and m.get_preferences().break_minutes == 0
    assert m.source_question(one(m, "name"), current.interaction_id) == question
    with sessions() as db:
        assert count(db, MemorySource) == 1 and count(db, MemoryRevision) == 2
    m.clear_preferences()
    assert h.linked_claim_count(chat.id) == 1
    h.delete(chat.id)
    h.append(None, "新聊天，SQLite 可能复用旧主键", "新答案")
    name = one(m, "name")
    assert name.evidence[0].turn_id is None and name.value == "小北"
    assert name.evidence[0].archived_at is not None
    with pytest.raises(ValueError):
        h.append(None, "不能重绑原话", "新答案", interaction_id=current.interaction_id)
    assert m.source_question(name, current.interaction_id) is None
    m.delete_profile()
    with sessions() as db:
        assert all(
            count(db, table) == 0 for table in (MemoryClaimRow, MemorySource, MemoryRevision)
        )


def test_retries_and_stale_edits_do_not_overwrite_newer_version(sessions):
    m = MemoryManager(sessions)
    key = uuid4().hex
    assert save_name(turn(m, interaction_id=key)) == "saved"
    assert save_name(turn(m, pytest.fail, interaction_id=key)) == "unchanged"
    assert save_name(turn(m, interaction_id=key), "重试的错误值") == "failed"
    old = one(m, "name")
    assert old.value == "小北" and len(old.evidence) == 1
    m.correct(old, "小南")
    for change in (
        lambda: m.correct(old, "过期"),
        lambda: m.forget(old),
        lambda: m.set_policy(old, SharePolicy.LOCAL),
    ):
        with pytest.raises(StaleClaim):
            change()
    assert save_name(turn(m, interaction_id=key)) == "failed"
    current = one(m, "name")
    assert current.value == "小南" and current.version == 2
    assert [e.origin for e in current.evidence] == ["correction", "chat"]


def test_failure_recording_source_rolls_back_business_value(sessions):
    m = MemoryManager(sessions)
    m.set_preferences(focus_minutes=40)
    with sessions.begin() as db:
        db.execute(
            text(
                "CREATE TRIGGER refuse BEFORE INSERT ON memory_revisions "
                "BEGIN SELECT RAISE(ABORT, 'fail'); END"
            )
        )
    with pytest.raises(IntegrityError):
        m.set_preferences(focus_minutes=50, break_minutes=0)
    assert m.get_preferences().focus_minutes == 40 and m.get_preferences().break_minutes is None
    assert one(m, "focus_minutes").version == 1
    with sessions() as db:
        assert count(db, MemorySource) == 1


def test_legacy_upgrade_and_persistent_permissions(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "0003")
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO users(id, name) VALUES(1, '我')")
        db.execute(
            "INSERT INTO study_preferences(user_id, focus_minutes, break_minutes) VALUES(1, 45, 0)"
        )
        db.execute(
            "INSERT INTO study_preferences(user_id, only_on, focus_minutes) VALUES(1, '2026-12-15', 25)"
        )
        db.execute("INSERT INTO chat_sessions VALUES('a', 1, '旧会话', CURRENT_TIMESTAMP)")
        db.execute("INSERT INTO chat_turns VALUES(1,'a','旧问题','旧回复',CURRENT_TIMESTAMP)")
    with open_database(path) as sessions:
        m = MemoryManager(sessions)
        assert len(m.list_claims()) == 3
        for c in m.list_claims():
            e = c.evidence[0]
            assert e.origin == "legacy" and e.role is None and e.turn_id is None
        m.restore_turns(History(sessions).read("a")[0])
        assert m.turn_count == 1
        m.set_policy(one(m, "focus_minutes"), SharePolicy.LOCAL)
        m.correct(one(m, "focus_minutes"), 60)
        m.forget(one(m, "focus_minutes", TODAY))
    with open_database(path) as sessions:
        m = MemoryManager(sessions)
        assert len(m.list_claims()) == 2 and m.get_preferences(TODAY).focus_minutes == 60
        assert one(m, "focus_minutes").policy == SharePolicy.LOCAL
        assert one(m, "focus_minutes").version == 2
        old_turns = History(sessions).read("a")[0]
        assert old_turns[0].question == "旧问题"
        m.restore_turns(old_turns)
        assert not m.get_messages()


@pytest.mark.parametrize("action", ["restrict", "forget", "correct", "delete"])
def test_context_revocation_across_open_chats_and_restore(sessions, action):
    m, other_page = MemoryManager(sessions), MemoryManager(sessions)
    h = History(sessions)
    m.update_profile(name="私密称呼")
    c = one(m, "name")
    ref = h.append(None, "我的名字", "私密称呼")
    other_page.restore_turns(h.read(ref.id)[0])
    m.add_turn("以前的消息", "私密称呼")
    assert other_page.turn_count == m.turn_count == 1
    if action == "restrict":
        m.set_policy(c, SharePolicy.LOCAL)
        m.set_policy(one(m, "name"), SharePolicy.ASK)
    elif action == "forget":
        m.forget(c)
    elif action == "delete":
        m.delete_profile()
    else:
        m.correct(c, "新名字")
    assert not m.get_messages() and not other_page.get_messages()
    h.append(ref.id, "新问", "新答")
    page = MemoryManager(sessions)
    all_turns = h.read(ref.id)[0]
    page.restore_turns(all_turns)
    assert len(all_turns) == 2 and [x["content"] for x in page.get_messages()] == ["新问", "新答"]


def test_owner_isolation_and_invalid_source(sessions):
    m, other = MemoryManager(sessions), MemoryManager(sessions, user_id=2)
    current = turn(m)
    save_name(current)
    other.update_profile(name="乙")
    c = one(m, "name")
    with pytest.raises(ValueError):
        History(sessions, owner_id=2).append(
            None, "伪造来源", "答", interaction_id=current.interaction_id
        )
    History(sessions).append(None, "用户消息", "助手消息", interaction_id=current.interaction_id)
    with pytest.raises(StaleClaim):
        other.source_question(c, current.interaction_id)
    with pytest.raises(StaleClaim):
        other.set_policy(c, SharePolicy.LOCAL)
    with pytest.raises(StaleClaim):
        other.forget(c)
    assert other.source_question(one(other, "name"), current.interaction_id) is None
    assert one(other, "name").value == "乙"
    assert one(m, "name").policy == SharePolicy.ASK


def test_local_only_blocks_recall_tool_and_dated_fallback(sessions):
    m = MemoryManager(sessions)
    m.update_profile(name="隐私名", major="物理")
    m.set_policy(one(m, "name"), SharePolicy.LOCAL)
    current = turn(m, pytest.fail)
    messages = current.prepare_messages(
        [
            {"role": "system", "content": "规则"},
            {"role": "assistant", "content": "隐私名"},
            {"role": "user", "content": "我叫什么名字？"},
        ]
    )
    assert "隐私名" not in str(messages) and "共享权限" in current.tools.local_reply
    result = (
        turn(m, pytest.fail)
        .tools.execute("get_user_profile", '{"fields":["name","major"]}')
        .content
    )
    assert json.loads(result) == {"status": "cancelled"}
    assert "物理" in turn(m).tools.execute("get_user_profile", '{"fields":["major"]}').content
    m.set_preferences(focus_minutes=45, break_minutes=0)
    m.set_preferences(only_on=TODAY, study_end=time(21))
    m.set_policy(one(m, "focus_minutes"), SharePolicy.LOCAL)
    args = '{"scope":"今天","fields":["focus_minutes"]}'
    assert json.loads(
        turn(m, pytest.fail).tools.execute("get_study_preferences", args).content
    ) == {"status": "cancelled"}
    m.set_preferences(only_on=TODAY, focus_minutes=25)
    assert (
        json.loads(turn(m).tools.execute("get_study_preferences", args).content)["focus_minutes"]
        == 25
    )
    m.set_policy(one(m, "focus_minutes", TODAY), SharePolicy.LOCAL)
    m.set_policy(one(m, "focus_minutes"), SharePolicy.ASK)
    assert json.loads(
        turn(m, pytest.fail).tools.execute("get_study_preferences", args).content
    ) == {"status": "cancelled"}


def test_revocation_while_prompting_and_stale_write_preview(sessions):
    m = MemoryManager(sessions)
    m.update_profile(name="林")

    def revoke(_):
        m.set_policy(one(m, "name"), SharePolicy.LOCAL)
        return True

    assert json.loads(
        turn(m, revoke).tools.execute("get_user_profile", '{"fields":["name"]}').content
    ) == {"status": "cancelled"}

    def change(_):
        m.correct(one(m, "name"), "本人修改")
        return True

    assert save_name(turn(m, change)) == "failed"
    assert one(m, "name").value == "本人修改"


def test_denied_temporary_and_no_automatic_evidence(sessions):
    m = MemoryManager(sessions)
    assert save_name(turn(m, lambda _: False)) == "cancelled"
    temp = MemoryManager(sessions, temporary=True)
    current = turn(temp, pytest.fail, semantic_request=pytest.fail)
    current.prepare_messages([{"role": "user", "content": "请记住我叫小北"}])
    assert save_name(current) == "cancelled"
    assert "cancelled" in current.tools.execute("get_user_profile", '{"fields":["name"]}').content
    with pytest.raises(PermissionError):
        temp.set_preferences(focus_minutes=20)
    with sessions() as db:
        assert count(db, MemorySource) == count(db, MemoryRevision) == 0
    assert not m.list_claims()


def test_correct_all_types_and_clear_last_value(sessions):
    m = MemoryManager(sessions)
    m.set_basic_profile("甲", "音乐", 2)
    m.update_profile(education_level="graduate")
    m.set_preferences(only_on=TODAY, study_end=time(21), break_minutes=5)
    m.correct(one(m, "education_level"), "master")
    m.correct(one(m, "grade"), 3)
    m.correct(one(m, "study_end", TODAY), "21:30")
    m.correct(one(m, "break_minutes", TODAY), 0)
    with pytest.raises(ValueError):
        m.correct(one(m, "break_minutes", TODAY), -1)
    assert m.get_profile().education_level == "master" and m.get_profile().grade == 3
    assert m.get_preferences(TODAY).study_end == time(21, 30)
    assert m.get_preferences(TODAY).break_minutes == 0
    m.set_basic_profile("乙", None, None)
    assert {c.field for c in m.list_claims()} == {
        "name",
        "education_level",
        "study_end",
        "break_minutes",
    }
    for claim in m.list_claims():
        m.forget(claim)
    assert not m.list_claims() and m.get_profile().name == "我"
    assert m.get_preferences(TODAY).study_end is None
    with sessions() as db:
        assert count(db, MemorySource) == 0
