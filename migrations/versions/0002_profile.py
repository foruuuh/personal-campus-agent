"""扩充用户资料。只追加列，避免重建父表时级联删除学习偏好。"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    for name in ("university", "college", "research_direction"):
        op.add_column("users", sa.Column(name, sa.String()))
    op.add_column(
        "users",
        sa.Column(
            "education_level",
            sa.String(16),
            sa.CheckConstraint("education_level IN ('undergraduate', 'graduate', 'master', 'phd')"),
        ),
    )
    for name in ("created_at", "updated_at"):
        op.add_column("users", sa.Column(name, sa.DateTime()))
    # 旧数据没有历史时间，以迁移时间作为首次记录的时间，统一用 UTC。
    op.execute("UPDATE users SET created_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP")


def downgrade():
    for name in (
        "updated_at",
        "created_at",
        "education_level",
        "research_direction",
        "college",
        "university",
    ):
        op.drop_column("users", name)
