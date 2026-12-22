"""主聊天、专题和带版本记录的任务。旧会话不自动加入任何专题。"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade():
    op.add_column(
        "chat_turns", sa.Column("allow_context", sa.Boolean(), nullable=False, server_default="1")
    )
    op.create_table(
        "topics",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.UniqueConstraint("owner_id", "name"),
    )
    op.create_table(
        "chat_bindings",
        sa.Column(
            "session_id",
            sa.String(),
            sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("topic_id", sa.Integer(), sa.ForeignKey("topics.id")),
    )
    op.create_index(
        "uq_main_chat",
        "chat_bindings",
        ["owner_id"],
        unique=True,
        sqlite_where=sa.text("topic_id IS NULL"),
    )
    op.create_table(
        "tasks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("topic_id", sa.Integer(), sa.ForeignKey("topics.id")),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("open_title", sa.String()),
        sa.UniqueConstraint("owner_id", "topic_id", "open_title"),
    )
    op.create_index(
        "uq_main_open_task",
        "tasks",
        ["owner_id", "open_title"],
        unique=True,
        sqlite_where=sa.text("topic_id IS NULL"),
    )
    op.create_table(
        "task_revisions",
        sa.Column(
            "task_id", sa.Integer(), sa.ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("due", sa.String()),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("progress", sa.String(), nullable=False),
        sa.Column("dependency", sa.String(), nullable=False),
        sa.Column("origin", sa.String(), nullable=False),
        sa.Column("interaction_id", sa.String(), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column(
            "turn_id",
            sa.Integer(),
            sa.ForeignKey("chat_turns.id", ondelete="SET NULL"),
            unique=True,
        ),
        sa.Column("archived_at", sa.DateTime()),
        sa.CheckConstraint("status IN ('todo','doing','done','cancelled')"),
        sa.CheckConstraint("origin IN ('manual','chat')"),
    )


def downgrade():
    # 旧版无法识别按轮限制。保留聊天供用户查看，但不能恢复这些轮次给模型。
    op.execute("UPDATE chat_turns SET context_epoch = -1 WHERE allow_context = 0")
    op.drop_table("task_revisions")
    op.drop_table("tasks")
    op.drop_table("chat_bindings")
    op.drop_table("topics")
    op.drop_column("chat_turns", "allow_context")
