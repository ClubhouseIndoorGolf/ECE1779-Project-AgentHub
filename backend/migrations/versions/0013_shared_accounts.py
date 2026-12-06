"""Persist shared-account protection through the normal migration/bootstrap rollout.
通过现有迁移与初始化流程持久化共享账号保护。
"""

import sqlalchemy as sa
from alembic import op

revision = "0013_shared_accounts"
down_revision = "0012_merge_accounts_demo"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("is_shared", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade():
    op.drop_column("users", "is_shared")
