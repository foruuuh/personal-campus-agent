"""核心授权绑定记忆版本，自动整理只保留来源指针。"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade():
    for name in ("memory_claims", "portrait_entries"):
        op.add_column(name, sa.Column("core_version", sa.Integer(), nullable=True))
    op.create_table(
        "memory_options",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("background", sa.Boolean(), nullable=False),
        sa.Column("interval", sa.Integer(), nullable=False),
        sa.Column("batch_size", sa.Integer(), nullable=False),
        sa.Column("auto_notes", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "memory_jobs",
        sa.Column(
            "turn_id",
            sa.Integer(),
            sa.ForeignKey("chat_turns.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("interaction_id", sa.String(), nullable=False),
        sa.Column("topic_id", sa.Integer(), nullable=True),
        sa.Column("scene", sa.String(), nullable=False),
        sa.Column("signals", sa.String(), nullable=False),
    )


def downgrade():
    op.drop_table("memory_jobs")
    op.drop_table("memory_options")
    for name in ("portrait_entries", "memory_claims"):
        op.drop_column(name, "core_version")
