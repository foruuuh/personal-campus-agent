"""深大公文通本地收件箱与栏目同步进度。"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade():
    op.create_table(
        "szu_notices",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("notice_id", sa.String(), primary_key=True),
        sa.Column("id_key", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("listed_on", sa.Date()),
        sa.Column("event_time", sa.String()),
        sa.Column("location", sa.String()),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("read_at", sa.DateTime()),
        sa.Column("detail_json", sa.String()),
    )
    op.create_index("ix_szu_notices_owner_date", "szu_notices", ["owner_id", "listed_on"])
    op.create_index("ix_szu_notices_owner_read", "szu_notices", ["owner_id", "read_at"])
    op.create_table(
        "szu_section_state",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("category", sa.String(), primary_key=True),
        sa.Column("home_signature", sa.String(), nullable=False),
    )


def downgrade():
    op.drop_table("szu_section_state")
    op.drop_table("szu_notices")
