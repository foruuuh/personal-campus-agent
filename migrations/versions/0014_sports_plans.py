"""预约与本机待办、提醒的关联。"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade():
    op.create_table(
        "sports_plans",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("order_key", sa.String(), primary_key=True),
        sa.Column("account_key", sa.String(), nullable=False),
        sa.Column("starts", sa.Integer(), nullable=False),
        sa.Column("pending", sa.Boolean(), nullable=False),
        sa.Column("add_task", sa.Boolean(), nullable=False),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id", ondelete="SET NULL")),
        sa.Column("remind_at", sa.Integer()),
    )


def downgrade():
    op.drop_table("sports_plans")
