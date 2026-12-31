"""按账号开启新增公文精筛。旧账号默认继续使用本机匹配。"""

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"


def upgrade():
    op.add_column(
        "szu_inbox_settings",
        sa.Column("llm_filter", sa.Boolean(), nullable=False, server_default="0"),
    )
    op.add_column("szu_notices", sa.Column("filter_key", sa.String(), nullable=True))
    op.add_column("szu_notices", sa.Column("interest_index", sa.Integer(), nullable=True))


def downgrade():
    with op.batch_alter_table("szu_notices") as batch:
        batch.drop_column("interest_index")
        batch.drop_column("filter_key")
    with op.batch_alter_table("szu_inbox_settings") as batch:
        batch.drop_column("llm_filter")
