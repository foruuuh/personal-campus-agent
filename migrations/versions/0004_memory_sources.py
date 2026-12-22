"""按用户、字段和日期记录权限与来源，保留已有资料和聊天。"""

from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.add_column(
        "chat_turns", sa.Column("context_epoch", sa.Integer(), nullable=False, server_default="0")
    )
    op.create_table(
        "context_epochs",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("epoch", sa.Integer(), nullable=False),
    )
    claims = op.create_table(
        "memory_claims",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "owner_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("field", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("policy", sa.String(), nullable=False),
        sa.UniqueConstraint("owner_id", "field", "scope"),
        sa.CheckConstraint("policy IN ('ask', 'local')"),
        sa.CheckConstraint("version >= 1"),
    )
    sources = op.create_table(
        "memory_sources",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "owner_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("origin", sa.String(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.Column("archived_at", sa.DateTime()),
        sa.Column(
            "turn_id",
            sa.Integer(),
            sa.ForeignKey("chat_turns.id", ondelete="SET NULL"),
            unique=True,
        ),
        sa.CheckConstraint("origin IN ('manual', 'chat', 'correction', 'legacy')"),
    )
    op.create_index("ix_memory_sources_owner", "memory_sources", ["owner_id"])
    revisions = op.create_table(
        "memory_revisions",
        sa.Column(
            "claim_id",
            sa.String(),
            sa.ForeignKey("memory_claims.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column(
            "source_id",
            sa.String(),
            sa.ForeignKey("memory_sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.UniqueConstraint("claim_id", "source_id"),
    )

    # 只知道导入时间。不能凭聊天文本相似度猜测用户当时确认了哪句话。
    db = op.get_bind()
    for table, owner, fields in (
        (
            "users",
            "id",
            (
                "name",
                "university",
                "college",
                "major",
                "education_level",
                "grade",
                "research_direction",
            ),
        ),
        ("study_preferences", "user_id", ("study_end", "focus_minutes", "break_minutes")),
    ):
        for row in db.execute(sa.text(f"SELECT * FROM {table}")).mappings():
            scope = row.get("only_on") or "global"
            keys = [
                key
                for key in fields
                if row[key] is not None and not (key == "name" and row[key] == "我")
            ]
            if not keys:
                continue
            source_id = uuid4().hex
            db.execute(
                sources.insert().values(
                    id=source_id,
                    owner_id=row[owner],
                    origin="legacy",
                    recorded_at=sa.func.current_timestamp(),
                )
            )
            for key in keys:
                claim_id = uuid4().hex
                db.execute(
                    claims.insert().values(
                        id=claim_id,
                        owner_id=row[owner],
                        field=key,
                        scope=scope,
                        version=1,
                        policy="ask",
                    )
                )
                db.execute(
                    revisions.insert().values(claim_id=claim_id, source_id=source_id, version=1)
                )


def downgrade():
    op.drop_table("memory_revisions")
    op.drop_table("memory_sources")
    op.drop_table("memory_claims")
    op.drop_table("context_epochs")
    op.drop_column("chat_turns", "context_epoch")
