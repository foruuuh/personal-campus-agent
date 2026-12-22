"""桌面历史的事务、分页、用户隔离和旧库升级。"""

import pytest
from alembic import command
from alembic.config import Config
from app.db.database import PROJECT_ROOT, open_database
from app.db.history import PAGE_SIZE, History
from app.db.models import ChatTurn, User
from app.memory import MemoryManager
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError


def test_upgrade_reopen_and_remove_one_session(tmp_path, monkeypatch):
    path = tmp_path / "campus.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "0002")
    with open_database(path) as sessions:
        chats = History(sessions)
        first = chats.append(None, "量子力学\n问题", "**入门**")
        second = chats.append(None, "另一段", "另一个回答")
        assert chats.append(first.id, "继续", "第二轮") == first
        with sessions() as session:
            assert not session.get(User, 1)  # 聊天不自动创建个人资料
        MemoryManager(sessions).set_basic_profile("示例", "数学", 1)
    with open_database(path) as sessions:
        chats = History(sessions)
        assert chats.list_chats() == [first, second]
        assert first.title == "量子力学"
        turns, more = chats.read(first.id)
        assert not more
        assert [(t.question, t.answer) for t in turns] == [
            ("量子力学\n问题", "**入门**"),
            ("继续", "第二轮"),
        ]
        chats.delete(first.id)
        assert chats.list_chats() == [second]
        with sessions() as session:
            assert session.scalar(select(func.count()).select_from(ChatTurn)) == 1
        assert MemoryManager(sessions).get_profile().name == "示例"
        MemoryManager(sessions).delete_profile()
        assert chats.list_chats() == [second]
        with pytest.raises(LookupError):
            chats.append(first.id, "过期窗口", "不能重建已删除对话")


def test_history_owner_and_pagination(tmp_path):
    with open_database(tmp_path / "test.db") as sessions:
        chats = History(sessions)
        other = History(sessions, owner_id=2)
        ref = chats.append(None, "0", "答")
        for i in range(1, PAGE_SIZE + 3):
            chats.append(ref.id, str(i), "答")
        assert not other.list_chats() and other.read(ref.id) == ([], False)
        with pytest.raises(LookupError):
            other.append(ref.id, "问", "答")
        other.delete(ref.id)
        current, more = chats.read(ref.id)
        assert more and len(current) == PAGE_SIZE
        older, more = chats.read(ref.id, before=current[0].id)
        assert not more
        assert [int(t.question) for t in older + current] == list(range(PAGE_SIZE + 3))


def test_no_local_or_partial_history_and_insert_is_atomic(tmp_path):
    with open_database(tmp_path / "test.db") as sessions:
        chats = History(sessions)
        for pair in [("", "答"), ("问", " "), (" /profile", "私人资料")]:
            with pytest.raises(ValueError):
                chats.append(None, *pair)
        with sessions.begin() as db:
            db.execute(
                text(
                    "CREATE TRIGGER fail BEFORE INSERT ON chat_turns "
                    "BEGIN SELECT RAISE(ABORT, 'interrupted'); END"
                )
            )
        with pytest.raises(IntegrityError):
            chats.append(None, "未提交的问题", "未提交的回答")
        assert chats.list_chats() == []
