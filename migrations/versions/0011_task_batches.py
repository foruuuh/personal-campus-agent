"""同一轮可确认多项待办。保留原有版本、来源和任务状态。"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"

# SQLite 反射时不会保留旧表中未命名的 CHECK，重建时显式带上。
CHECKS = (
    sa.CheckConstraint("status IN ('todo','doing','done','cancelled')"),
    sa.CheckConstraint("origin IN ('manual','chat')"),
)


def upgrade():
    with op.batch_alter_table(
        "task_revisions",
        naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"},
        table_args=CHECKS,
    ) as batch:
        batch.add_column(
            sa.Column("priority", sa.String(), nullable=False, server_default="medium")
        )
        batch.add_column(sa.Column("batch_index", sa.Integer(), nullable=False, server_default="0"))
        batch.create_check_constraint("ck_task_priority", "priority IN ('low','medium','high')")
        batch.create_check_constraint("ck_task_index", "batch_index >= 0")
        for column in ("interaction_id", "turn_id"):
            batch.drop_constraint(f"uq_task_revisions_{column}", type_="unique")
            batch.create_unique_constraint(f"uq_task_batch_{column}", [column, "batch_index"])


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM task_revisions WHERE batch_index > 0")):
        raise RuntimeError("旧版无法保留多条任务与同一来源的关联，已停止降级。")
    with op.batch_alter_table("task_revisions", table_args=CHECKS) as batch:
        for column in ("interaction_id", "turn_id"):
            batch.drop_constraint(f"uq_task_batch_{column}", type_="unique")
            batch.create_unique_constraint(f"uq_task_revisions_{column}", [column])
        batch.drop_constraint("ck_task_priority", type_="check")
        batch.drop_constraint("ck_task_index", type_="check")
        batch.drop_column("priority")
        batch.drop_column("batch_index")
