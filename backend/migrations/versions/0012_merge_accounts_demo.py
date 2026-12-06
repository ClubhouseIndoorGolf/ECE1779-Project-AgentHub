"""Join independently deployed account recovery and demo order schemas.
合并独立部署的账号恢复与演示订单结构，保留两侧已有数据。
"""

revision = "0012_merge_accounts_demo"
down_revision = ("0011_account_recovery", "0011_demo_order_batches")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
