"""Generate synthetic orders and one actionable ticket per batch.
生成模拟订单，并为每个批次创建一张可处理工单。
"""

from datetime import timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import Order, Ticket, demo_record_ids

# Keep the first sample eligible so each batch has a usable refund proposal scenario.
# 首笔样例满足退款条件，确保每个批次都能演示退款提案。
SAMPLES = (
    ("PAID", "DELIVERED", 12999, 5),
    ("PAID", "DELIVERED", 4500, 45),
    ("PAID", "DELIVERED", 7999, None),
    ("UNPAID", "DELIVERED", None, 4),
    ("PAID", "NOT_DELIVERED", 6500, None),
)


def allocate_records(session: Session, model: type[Order] | type[Ticket], rows: list[dict]) -> list[int]:
    """Skip IDs already used by administrator intake or older fixtures.
    跳过管理员录入或旧演示数据使用的编号。
    """
    # Keep the sample positions stable when a conflicting ID has to be replaced.
    # 重新分配冲突编号时保留样例位置，确保工单仍关联首笔符合退款条件的订单。
    pending = dict(enumerate(rows))
    saved = {}
    for _ in range(8):
        ids = session.scalars(
            select(demo_record_ids.next_value()).select_from(func.generate_series(1, len(pending)))
        )
        candidates = dict(zip(pending, ids, strict=True))
        inserted = set(
            session.scalars(
                insert(model)
                .values([dict(row, id=candidates[index]) for index, row in pending.items()])
                .on_conflict_do_nothing(index_elements=[model.id])
                .returning(model.id)
            )
        )
        for index, record_id in candidates.items():
            if record_id in inserted:
                saved[index] = record_id
                del pending[index]
        if not pending:
            return [saved[index] for index in range(len(rows))]
    raise HTTPException(503, "Could not allocate demo record numbers. Please try again.")


def generate_demo_orders(session: Session, user_id: UUID, count: int) -> tuple[list[int], int]:
    # Anchor all sample delivery dates to the same database clock used by the refund policy.
    # 所有样例的交付日期基于退款规则使用的同一数据库时钟。
    now = session.scalar(select(func.clock_timestamp()))
    rows = []
    for index in range(count):
        payment, fulfillment, amount, days_ago = SAMPLES[index % len(SAMPLES)]
        rows.append(
            {
                "assigned_user_id": user_id,
                "payment_status": payment,
                "fulfillment_status": fulfillment,
                "paid_total_minor": amount,
                "currency": "CAD",
                "delivered_at": now - timedelta(days=days_ago) if days_ago is not None else None,
            }
        )
    order_ids = allocate_records(session, Order, rows)
    (ticket_id,) = allocate_records(
        session, Ticket, [{"assigned_user_id": user_id, "order_id": order_ids[0]}]
    )
    return order_ids, ticket_id
