"""创建初始表，或接管由旧版 create_all 创建的同结构数据库。"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    expected = {
        "users": {"id", "name", "major", "grade"},
        "study_preferences": {
            "id",
            "user_id",
            "only_on",
            "study_end",
            "focus_minutes",
            "break_minutes",
        },
    }
    tables = set(inspector.get_table_names()) - {"alembic_version"}
    if tables:
        if tables != set(expected) or any(
            {col["name"] for col in inspector.get_columns(table)} != names
            for table, names in expected.items()
        ):
            raise RuntimeError("未识别的数据库结构，请检查 CAMPUS_DB_PATH。未执行升级。")
        return

    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("major", sa.String()),
        sa.Column("grade", sa.Integer()),
        sa.CheckConstraint("length(trim(name)) > 0"),
        sa.CheckConstraint("grade >= 1"),
    )
    op.create_table(
        "study_preferences",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("only_on", sa.Date()),
        sa.Column("study_end", sa.Time()),
        sa.Column("focus_minutes", sa.Integer()),
        sa.Column("break_minutes", sa.Integer()),
        sa.UniqueConstraint("user_id", "only_on"),
        sa.CheckConstraint("focus_minutes BETWEEN 1 AND 240"),
        sa.CheckConstraint("break_minutes BETWEEN 0 AND 240"),
        sa.CheckConstraint(
            "study_end IS NOT NULL OR focus_minutes IS NOT NULL OR break_minutes IS NOT NULL"
        ),
    )
    op.create_index(
        "uq_default_preferences",
        "study_preferences",
        ["user_id"],
        unique=True,
        sqlite_where=sa.text("only_on IS NULL"),
    )


def downgrade():
    op.drop_table("study_preferences")
    op.drop_table("users")
