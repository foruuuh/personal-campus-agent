"""分离校园密码、会话与本机工作区；升级不读取凭据，不迁移个人数据。"""

from secrets import randbits
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade():
    op.create_table(
        "campus_session_refs",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column("realm", sa.String(), primary_key=True),
        sa.Column("session_ref", sa.String(), nullable=False),
        sa.Column("account_key", sa.String()),
        sa.Column("sites", sa.JSON(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
    )
    # 旧会话和密码使用相同的随机编号、不同的系统凭据库服务名。
    op.execute(
        "INSERT INTO campus_session_refs (owner_id, realm, session_ref, active, sites) "
        "SELECT owner_id, realm, login_ref, 1, "
        """CASE WHEN realm='cas' THEN '["notices","sports","community"]' ELSE '["library"]' END """
        "FROM campus_identities"
    )
    devices = op.create_table(
        "workspace_devices",
        sa.Column("device", sa.Integer(), primary_key=True),
        sa.Column("salt", sa.String(), nullable=False),
        sa.Column("active_owner", sa.Integer()),
        sa.Column("guest_owner", sa.Integer(), nullable=False),
        sa.Column("legacy_pending", sa.Boolean(), nullable=False),
        sa.Column("legacy_candidate", sa.Integer()),
    )
    op.create_table(
        "campus_workspaces",
        sa.Column("owner_id", sa.Integer(), primary_key=True),
        sa.Column(
            "device", sa.Integer(), sa.ForeignKey("workspace_devices.device"), nullable=False
        ),
        sa.Column("account_key", sa.String(), nullable=False),
        sa.Column("mask", sa.String(), nullable=False),
        sa.UniqueConstraint("device", "account_key"),
    )

    # 只读取旧版各业务表的归属编号。保留原 owner 和所有外键，不复制个人资料。
    connection = op.get_bind()
    tables = (
        "chat_sessions",
        "chat_bindings",
        "context_epochs",
        "memory_claims",
        "memory_sources",
        "topics",
        "tasks",
        "portrait_entries",
        "portrait_opt_out",
        "memory_options",
        "memory_jobs",
        "szu_notices",
        "szu_section_state",
        "szu_inbox_settings",
        "sports_operations",
        "sports_plans",
    )
    owners = set(
        connection.scalars(
            sa.text(
                "SELECT id FROM users "
                + " ".join(f"UNION SELECT owner_id FROM {t}" for t in tables)
            )
        )
    )
    used = owners | set(connection.scalars(sa.text("SELECT owner_id FROM campus_identities")))
    for owner in owners:
        guest = randbits(52)
        while not guest or guest in used:
            guest = randbits(52)
        used.add(guest)
        connection.execute(
            devices.insert().values(
                device=owner,
                guest_owner=guest,
                salt=uuid4().hex,
                legacy_pending=True,
            )
        )


def downgrade():
    op.drop_table("campus_workspaces")
    op.drop_table("workspace_devices")
    op.drop_table("campus_session_refs")
