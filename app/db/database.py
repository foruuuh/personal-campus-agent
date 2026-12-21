"""创建本地 SQLite 数据库，业务代码通过 Session 使用它。"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import URL, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import Base


def database_path() -> Path:
    override = os.environ.get("CAMPUS_DB_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".local" / "share" / "personal-campus-agent" / "campus.db"


@contextmanager
def open_database(path: Path | None = None) -> Iterator[sessionmaker[Session]]:
    path = path or database_path()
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

    try:
        Base.metadata.create_all(engine)
        yield sessionmaker(engine)
    finally:
        engine.dispose()
