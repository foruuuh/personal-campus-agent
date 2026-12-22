"""每个桌面会话仅保留当前查询的本机引用。"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade():
    op.add_column("chat_sessions", sa.Column("last_query", sa.String(), nullable=True))


def downgrade():
    op.drop_column("chat_sessions", "last_query")
