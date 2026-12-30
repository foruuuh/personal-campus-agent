"""动态画像与事实共享版本链。保留画像主键、授权和原来的全部来源。"""

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"


def upgrade():
    # SQLite 表重建时反射会漏掉 0018 未命名的检查约束，显式保留。
    checks = (
        sa.CheckConstraint("kind in ('fact','episode')", name="ck_memory_kind"),
        sa.CheckConstraint("status in ('active','past','pending')", name="ck_memory_status"),
    )
    with op.batch_alter_table("memory_records", table_args=checks) as batch:
        batch.add_column(sa.Column("portrait_id", sa.String(), nullable=True))
        batch.create_foreign_key(
            "fk_memory_portrait", "portrait_entries", ["portrait_id"], ["id"], ondelete="CASCADE"
        )
    # 旧版可能已有多个独立目标。离线迁移无法推断替换关系，每条各自延续版本。
    op.execute("""
        INSERT INTO memory_records
        (id, owner_id, series, version, scope, kind, title, content, status,
         updated, local_only, reviewed, source_id, portrait_id)
        SELECT lower(hex(randomblob(16))), p.owner_id, p.id, p.version, p.scope, 'fact',
            CASE p.category WHEN 'goal' THEN '目标' WHEN 'interest' THEN '兴趣'
                 WHEN 'skill' THEN '能力自述' WHEN 'habit' THEN '习惯' ELSE '个人画像' END,
            p.value, 'active', p.updated_at, p.local_only, p.basis IN ('confirmed', 'corrected'),
            (SELECT e.turn_id FROM portrait_evidence e JOIN chat_turns t ON t.id=e.turn_id
             JOIN chat_sessions c ON t.session_id=c.id AND c.owner_id=p.owner_id
             WHERE e.entry_id=p.id ORDER BY e.created_at DESC LIMIT 1), p.id
        FROM portrait_entries p WHERE p.category <> 'preference' AND p.basis <> 'pending'
    """)


def downgrade():
    op.execute("DELETE FROM memory_records WHERE portrait_id IS NOT NULL")
    with op.batch_alter_table("memory_records") as batch:
        batch.drop_constraint("fk_memory_portrait", type_="foreignkey")
        batch.drop_column("portrait_id")
