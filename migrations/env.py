"""命令行和应用共用同一套数据库路径、连接设置和迁移脚本。"""

from alembic import context

from app.db.database import database_engine, database_path
from app.db.models import Base


def migrate(connection):
    context.configure(connection=connection, target_metadata=Base.metadata, transactional_ddl=True)
    with context.begin_transaction():
        context.run_migrations()


connection = context.config.attributes.get("connection")
if context.is_offline_mode():
    raise RuntimeError("需要连接 SQLite 来判断是否为旧版数据库，请省略 --sql。")
if connection is not None:
    migrate(connection)
else:
    engine = database_engine(database_path())
    try:
        with engine.begin() as connection:
            migrate(connection)
    finally:
        engine.dispose()
