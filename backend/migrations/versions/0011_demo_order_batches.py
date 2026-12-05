"""Store durable batch receipts and index account-scoped order listings.
保存持久化批次回执，并为按账号查询订单建立索引。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0011_demo_order_batches"
down_revision = "0010_browser_sessions"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(sa.schema.CreateSequence(sa.Sequence("demo_record_ids", start=100_000)))
    op.create_table(
        "demo_order_batches",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("submission_key", sa.Uuid(), primary_key=True),
        sa.Column("order_ids", ARRAY(sa.BigInteger()), nullable=False),
        sa.Column(
            "ticket_id", sa.BigInteger(), sa.ForeignKey("tickets.id", ondelete="RESTRICT"), nullable=False
        ),
    )
    op.create_index("ix_orders_assignee_id", "orders", ["assigned_user_id", "id"])
    op.create_index("ix_tickets_assignee_order_id", "tickets", ["assigned_user_id", "order_id", "id"])


def downgrade():
    op.drop_index("ix_tickets_assignee_order_id", table_name="tickets")
    op.drop_index("ix_orders_assignee_id", table_name="orders")
    op.drop_table("demo_order_batches")
    op.execute(sa.schema.DropSequence(sa.Sequence("demo_record_ids")))
