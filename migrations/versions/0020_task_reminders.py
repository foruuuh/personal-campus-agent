"""为每个工作区保存提醒选项和每项待办的最近一次投递状态。"""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"


def upgrade():
    op.create_table(
        "reminder_settings",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("lead_minutes", sa.Integer(), nullable=False),
        sa.Column("daily_hour", sa.Integer(), nullable=False),
        sa.Column("desktop_alerts", sa.Boolean(), nullable=False),
        sa.CheckConstraint("lead_minutes BETWEEN 0 AND 1440"),
        sa.CheckConstraint("daily_hour BETWEEN 0 AND 23"),
    )
    op.create_table(
        "task_reminder_states",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column(
            "task_id", sa.Integer(), sa.ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(), nullable=False),
        sa.Column("resume_at", sa.DateTime()),
        sa.CheckConstraint("stage IN ('soon', 'today', 'overdue', 'kept', 'snoozed')"),
        sa.CheckConstraint("(stage = 'snoozed') = (resume_at IS NOT NULL)"),
    )


def downgrade():
    op.drop_table("task_reminder_states")
    op.drop_table("reminder_settings")
