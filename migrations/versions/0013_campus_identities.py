"""独立存放各校园登录系统的凭据引用。迁移不需要访问系统凭据管理器。"""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade():
    op.create_table(
        "campus_identities",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("realm", sa.String(), primary_key=True),
        sa.Column("login_ref", sa.String(), nullable=False),
    )
    op.execute(
        """INSERT INTO campus_identities (owner_id, realm, login_ref)
           SELECT owner_id, 'cas', login_ref FROM szu_inbox_settings
           WHERE login_ref IS NOT NULL AND login_ref <> ''"""
    )
    op.drop_column("szu_inbox_settings", "login_ref")


def downgrade():
    op.add_column("szu_inbox_settings", sa.Column("login_ref", sa.String(), nullable=True))
    op.execute(
        """INSERT INTO szu_inbox_settings (owner_id, login_ref)
           SELECT owner_id, login_ref FROM campus_identities WHERE realm = 'cas'
           ON CONFLICT(owner_id) DO UPDATE SET login_ref = excluded.login_ref"""
    )
    op.drop_table("campus_identities")
