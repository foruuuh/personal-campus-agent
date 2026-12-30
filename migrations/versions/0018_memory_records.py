"""增加可修订的事实、情景、待审建议和每轮的记忆依赖。旧会话没有依赖清单。"""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"


def upgrade():
    op.add_column("chat_turns", sa.Column("memory_refs", sa.JSON(), nullable=True))
    op.create_table(
        "memory_records",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("series", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("scope", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("content", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("day", sa.Date()),
        sa.Column("updated", sa.DateTime(), nullable=False),
        sa.Column("local_only", sa.Boolean(), nullable=False),
        sa.Column("reviewed", sa.Boolean(), nullable=False),
        sa.Column("source_id", sa.Integer(), sa.ForeignKey("chat_turns.id", ondelete="SET NULL")),
        sa.UniqueConstraint("series", "version"),
        sa.CheckConstraint("kind in ('fact','episode')"),
        sa.CheckConstraint("status in ('active','past','pending')"),
    )
    op.create_index("ix_record_scope", "memory_records", ["owner_id", "scope", "status"])
    op.create_index(
        "uq_current_record",
        "memory_records",
        ["series"],
        unique=True,
        sqlite_where=sa.text("status = 'active'"),
    )
    op.create_table(
        "memory_proposals",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column(
            "turn_id",
            sa.Integer(),
            sa.ForeignKey("chat_turns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_index("ix_memory_proposals_owner_id", "memory_proposals", ["owner_id"])


def downgrade():
    op.drop_table("memory_proposals")
    op.drop_table("memory_records")
    op.drop_column("chat_turns", "memory_refs")
