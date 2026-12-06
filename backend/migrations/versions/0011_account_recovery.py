"""Add optional account recovery fields and shared authentication throttles.
添加可选的账号恢复字段与共享认证限流表，保留现有账号和业务数据。
"""

import sqlalchemy as sa
from alembic import op

revision = "0011_account_recovery"
down_revision = "0010_browser_sessions"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("email", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("recovery_code_hash", sa.Text(), nullable=True))
    op.create_unique_constraint("uq_users_email", "users", ["email"])
    op.create_table(
        "auth_rate_limits",
        sa.Column("bucket", sa.Text(), primary_key=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_auth_rate_limits_expires_at", "auth_rate_limits", ["expires_at"])


def downgrade():
    op.drop_table("auth_rate_limits")
    op.drop_constraint("uq_users_email", "users", type_="unique")
    op.drop_column("users", "recovery_code_hash")
    op.drop_column("users", "email")
