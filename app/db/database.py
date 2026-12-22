"""创建本地 SQLite 数据库，业务代码通过 Session 使用它。"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def database_path() -> Path:
    override = os.environ.get("CAMPUS_DB_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".local" / "share" / "personal-campus-agent" / "campus.db"


def database_engine(path: Path) -> Engine:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    engine = create_engine(
        URL.create("sqlite", database=str(path)),
        connect_args={"autocommit": False},
        hide_parameters=True,
    )

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        # 在事务外为每条新连接开启 SQLite 外键检查。
        connection.autocommit = True
        try:
            connection.execute("PRAGMA foreign_keys=ON").close()
        finally:
            connection.autocommit = False

    return engine


@contextmanager
def open_database(path: Path | None = None) -> Iterator[sessionmaker[Session]]:
    engine = database_engine(path or database_path())
    try:
        # 复用当前连接，确保临时数据库不会意外迁移到个人数据库。
        with engine.begin() as connection:
            config = Config(str(PROJECT_ROOT / "alembic.ini"))
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        yield sessionmaker(engine)
    finally:
        engine.dispose()
