"""按工作区记录每日简报设置、领取日期和最近一次建议。"""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"


def upgrade():
    op.create_table(
        "daily_briefings",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("hour", sa.Integer(), nullable=False),
        sa.Column("minute", sa.Integer(), nullable=False),
        sa.Column("use_model", sa.Boolean(), nullable=False),
        sa.Column("desktop_alerts", sa.Boolean(), nullable=False),
        sa.Column("delivered_day", sa.Date()),
        sa.Column("model_day", sa.Date()),
        sa.Column("model_pending", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("signature", sa.String()),
        sa.Column("plan_json", sa.String()),
        sa.CheckConstraint("hour BETWEEN 0 AND 23"),
        sa.CheckConstraint("minute BETWEEN 0 AND 59"),
        sa.CheckConstraint("(signature IS NULL) = (plan_json IS NULL)"),
    )


def downgrade():
    op.drop_table("daily_briefings")
