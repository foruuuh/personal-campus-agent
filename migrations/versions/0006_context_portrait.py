"""按会话增量摘要、场景画像与证据。升级时不扫描旧对话。"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.create_table(
        "chat_digests",
        sa.Column(
            "session_id",
            sa.String(),
            sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("through_id", sa.Integer(), nullable=False),
        sa.Column("covered", sa.Integer(), nullable=False),
        sa.Column("notes", sa.String(), nullable=False),
    )
    op.create_table(
        "portrait_entries",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("scope", sa.Integer(), nullable=False),
        sa.Column("scene", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("slot", sa.String(), nullable=False),
        sa.Column("value", sa.String(), nullable=False),
        sa.Column("basis", sa.String(), nullable=False),
        sa.Column("local_only", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("owner_id", "scope", "scene", "slot"),
    )
    op.create_table(
        "portrait_evidence",
        sa.Column(
            "entry_id",
            sa.String(),
            sa.ForeignKey("portrait_entries.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("interaction_id", sa.String(), primary_key=True),
        sa.Column("turn_id", sa.Integer(), sa.ForeignKey("chat_turns.id", ondelete="CASCADE")),
        sa.Column("origin", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "portrait_opt_out",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("category", sa.String(), primary_key=True),
    )


def downgrade():
    for table in ("portrait_opt_out", "portrait_evidence", "portrait_entries", "chat_digests"):
        op.drop_table(table)
