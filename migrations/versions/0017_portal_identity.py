"""单独记录办事大厅身份摘要。旧工作区等待实际验证，不从登录名推断。"""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"


def upgrade():
    op.add_column("campus_workspaces", sa.Column("portal_key", sa.String(), nullable=True))
    op.create_index(
        "uq_workspace_portal", "campus_workspaces", ["device", "portal_key"], unique=True
    )
    op.create_index(
        "uq_workspace_device_owner", "campus_workspaces", ["device", "owner_id"], unique=True
    )
    op.create_table(
        "campus_workspace_aliases",
        sa.Column("device", sa.Integer(), primary_key=True),
        sa.Column("account_key", sa.String(), primary_key=True),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["device", "owner_id"],
            ["campus_workspaces.device", "campus_workspaces.owner_id"],
            onupdate="CASCADE",
            ondelete="CASCADE",
        ),
    )


def downgrade():
    op.drop_table("campus_workspace_aliases")
    op.drop_index("uq_workspace_device_owner", table_name="campus_workspaces")
    op.drop_index("uq_workspace_portal", table_name="campus_workspaces")
    op.drop_column("campus_workspaces", "portal_key")
