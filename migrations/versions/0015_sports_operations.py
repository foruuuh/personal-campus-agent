"""保留已确认的场馆操作，允许中断后只读核对。"""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"


def upgrade():
    op.create_table(
        "sports_operations",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("operation_id", sa.String(), primary_key=True),
        sa.Column("run_id", sa.String()),
        sa.Column("account_key", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("target_key", sa.String(), nullable=False),
        sa.Column("location_key", sa.String()),
        sa.Column("order_key", sa.String()),
        sa.Column("previous_keys", sa.JSON(), nullable=False),
        sa.Column("starts", sa.Integer(), nullable=False),
        sa.Column("add_task", sa.Boolean(), nullable=False),
        sa.Column("minutes", sa.Integer()),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "uq_sports_active_operation",
        "sports_operations",
        ["owner_id", "account_key", "action", "target_key"],
        unique=True,
        sqlite_where=sa.text(
            "status IN ('unverified', 'pending_payment', 'booked', 'cancelled_order')"
        ),
    )
    op.create_index(
        "ix_sports_operation_status", "sports_operations", ["owner_id", "status", "account_key"]
    )


def downgrade():
    op.drop_table("sports_operations")
