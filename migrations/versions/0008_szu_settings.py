"""公文通定时同步和个性化提醒设置。"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade():
    op.create_table(
        "szu_inbox_settings",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("interval", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("personalized", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("desktop_alerts", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("last_sync", sa.DateTime()),
    )


def downgrade():
    op.drop_table("szu_inbox_settings")
