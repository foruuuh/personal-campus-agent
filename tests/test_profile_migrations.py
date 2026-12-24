import sqlite3
from contextlib import closing
from datetime import date, time

import pytest
from alembic import command
from alembic.config import Config
from app.db.database import PROJECT_ROOT, open_database
from app.db.models import EducationLevel, User
from app.db.profiles import StudySettings, get_preferences, update_profile
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError


def test_legacy_database_survives_upgrade_and_reopen(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    monkeypatch.setenv("CAMPUS_DB_PATH", str(path))
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "0001")
    with closing(sqlite3.connect(path)) as db, db:
        # 还原旧项目使用 create_all 建表之后的状态，没有任何版本记录。
        db.execute("DROP TABLE alembic_version")
        db.execute("INSERT INTO users VALUES (7, '小明', '数学', 2)")
        db.execute("INSERT INTO study_preferences VALUES (1, 7, NULL, '21:00', 45, 0)")
        db.execute("INSERT INTO study_preferences VALUES (2, 7, '2026-12-15', '22:00', NULL, NULL)")

    with open_database(path) as sessions, sessions.begin() as session:
        user = session.get(User, 7)
        assert (user.name, user.major, user.grade) == ("小明", "数学", 2)
        assert user.created_at is not None
        created = user.created_at
        assert user.updated_at == created
        assert user.university is None and user.education_level is None
        update_profile(session, 7, university="示例大学", education_level=EducationLevel.MASTER)

    with open_database(path) as sessions, sessions() as session:
        assert session.scalar(text("SELECT version_num FROM alembic_version")) == "0012"
        assert session.execute(text("PRAGMA foreign_key_check")).all() == []
        user = session.get(User, 7)
        assert user.major == "数学" and user.university == "示例大学"
        assert user.education_level is EducationLevel.MASTER
        assert user.created_at == created and user.updated_at > created
        assert get_preferences(session, 7) == StudySettings(time(21), 45, 0)
        assert get_preferences(session, 7, date(2026, 12, 15)) == StudySettings(time(22), 45, 0)
        with pytest.raises(IntegrityError):
            session.execute(text("UPDATE users SET education_level = 'unknown' WHERE id = 7"))

    command.check(config)


def test_unknown_old_schema_is_untouched(tmp_path):
    path = tmp_path / "other.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE users (other TEXT)")
        db.execute("INSERT INTO users VALUES ('preserve')")
    with pytest.raises(RuntimeError, match="未识别"), open_database(path):
        pytest.fail("不能接管其他数据库")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM users").fetchall() == [("preserve",)]
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
            ("users",)
        ]
