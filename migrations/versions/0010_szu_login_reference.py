"""公文通只在本地配置中保存系统钥匙串的条目标识。"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade():
    op.add_column("szu_inbox_settings", sa.Column("login_ref", sa.String(), nullable=True))


def downgrade():
    op.drop_column("szu_inbox_settings", "login_ref")
