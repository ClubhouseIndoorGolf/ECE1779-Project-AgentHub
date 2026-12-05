# Verify API behavior, ownership, transactional writes and worker recovery.
# 验证接口行为、访问归属、事务写入和 worker 恢复。

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from pydantic import ValidationError
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.db import SessionLocal, engine
from app.event_store import read_event_head, read_events
from app.manage import save_user, seed_demo_orders
from app.models import (
    Base,
    Conversation,
    ConversationEvent,
    ConversationEventHead,
    Execution,
    Job,
    Message,
    Order,
    ResolutionProposal,
    Ticket,
    User,
)
from app.refund_eligibility import evaluate_refund_eligibility, parse_refund_order_id
from app.support_workflow import PrepareRefund, prepare_refund
from app.ticket_lookup import parse_ticket_id
from app.worker import LostLease, claim_job, complete_job, run_once


def submit(client, content="Hello", key=None, conversation=None):
    conversation = conversation or client.post("/conversations", json={}).json()["id"]
    payload = {"content": content, "submission_key": str(key or uuid4())}
    response = client.post(f"/conversations/{conversation}/messages", json=payload)
    assert response.status_code == 202, response.text
    return conversation, payload, response.json()


def expire(job_id):
    with SessionLocal.begin() as session:
        job = session.get(Job, job_id)
        job.lease_expires_at = session.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)


def test_health_and_authentication(client):
    assert client.get("/health", auth=None).json()["database"] == "ok"
    assert client.get("/conversations", auth=None).status_code == 401
    assert client.get("/me", auth=("alice", "wrong")).status_code == 401
    assert "password_hash" not in client.get("/me").json()
    with SessionLocal.begin() as session:
        session.scalar(select(User).where(User.username == "alice")).is_active = False
    assert client.get("/conversations").status_code == 401


def test_development_account_accepts_one_character_password(client):
    """Allow single-character passwords when creating and resetting a development account.
    验证开发账号创建和重置密码时均可使用一个字符的密码。
    """
    save_user("short-password", "1")
    assert client.get("/me", auth=("short-password", "1")).status_code == 200
    save_user("short-password", "2", reset=True)
    assert client.get("/me", auth=("short-password", "1")).status_code == 401
    assert client.get("/me", auth=("short-password", "2")).status_code == 200
    with pytest.raises(ValueError, match="non-empty"):
        save_user("short-password", "", reset=True)


def test_fixed_reply_pipeline_and_pagination(client):
    """Keep ordinary fixed chat on its original path without a business result.
    验证普通固定回复沿用原流程，不生成业务执行记录。
    """
    conversation, _, receipt = submit(client)
    assert client.get(f"/jobs/{receipt['job_id']}").json()["status"] == "QUEUED"
    assert run_once("test-worker")
    assert not run_once("test-worker")
    messages = client.get(f"/conversations/{conversation}/messages").json()
    assert [m["seq"] for m in messages] == [1, 2]
    assert all("execution_id" not in message for message in messages)
    assert messages[1]["reply_to_message_id"] == receipt["message_id"]
    assert messages[1]["content"] == "Message received."
    assert client.get(f"/jobs/{receipt['job_id']}").json()["status"] == "SUCCEEDED"
    assert len(client.get(f"/conversations/{conversation}/messages?after_seq=1&limit=1").json()) == 1
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Execution)) == 0


def test_order_intake_requires_configured_admin_and_active_assignee(client, accounts, monkeypatch):
    payload = {"order_id": 9010, "assigned_username": "alice"}
    monkeypatch.delenv("ORDER_ADMIN_USERNAME", raising=False)
    assert client.post("/orders", json=payload).status_code == 403

    monkeypatch.setenv("ORDER_ADMIN_USERNAME", "alice")
    bob = ("bob", "bob-test-password")
    assert client.post("/orders", json=payload, auth=None).status_code == 401
    assert client.post("/orders", json=payload, auth=bob).status_code == 403

    with SessionLocal.begin() as session:
        session.get(User, accounts[1]).is_active = False
    for assignee in ("missing-user", "bob"):
        response = client.post("/orders", json={**payload, "assigned_username": assignee})
        assert response.status_code == 404
        assert response.json() == {"detail": "Assigned account not found"}
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Order)) == 0

    for status in (201, 200):
        response = client.post("/orders", json=payload)
        assert response.status_code == status
        assert response.json() == {"order_id": "9010"}


def test_order_intake_deduplicates_and_preserves_refund_ownership(client, accounts, monkeypatch):
    monkeypatch.setenv("ORDER_ADMIN_USERNAME", "bob")
    alice, bob = client.auth, ("bob", "bob-test-password")
    delivered_at = datetime.now(UTC) - timedelta(days=1)
    payload = {
        "order_id": 9011,
        "assigned_username": "alice",
        "payment_status": "PAID",
        "fulfillment_status": "DELIVERED",
        "paid_total_minor": 12999,
        "currency": "CAD",
        "delivered_at": delivered_at.isoformat(),
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = [pool.submit(client.post, "/orders", json=payload, auth=bob) for _ in range(2)]
        responses = [write.result() for write in writes]
    assert sorted(response.status_code for response in responses) == [200, 201]
    assert all(response.json() == {"order_id": "9011"} for response in responses)

    equivalent_time = delivered_at.astimezone(timezone(timedelta(hours=-5)))
    retry = client.post("/orders", json={**payload, "delivered_at": equivalent_time.isoformat()}, auth=bob)
    assert retry.status_code == 200
    assert retry.json() == responses[0].json()

    for change in ({"paid_total_minor": 1}, {"assigned_username": "bob"}):
        response = client.post("/orders", json={**payload, **change}, auth=bob)
        assert response.status_code == 409
        assert response.json()["code"] == "ORDER_ID_CONFLICT"

    with SessionLocal() as session:
        order = session.scalars(select(Order)).one()
        assert order.assigned_user_id == accounts[0]
        assert order.paid_total_minor == 12999
        assert order.delivered_at == delivered_at

    for auth, outcome, amount in [(alice, "ELIGIBLE", "12999"), (bob, "NOT_FOUND", None)]:
        client.auth = auth
        conversation, _, _ = submit(client, "Can order 9011 be refunded?")
        assert run_once("order-intake-worker")
        history = client.get(f"/conversations/{conversation}/messages").json()
        result = client.get(f"/executions/{history[0]['execution_id']}")
        assert result.status_code == 200
        assert result.json()["outcome"] == outcome
        assert result.json()["refund_amount_minor"] == amount


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"order_id": True},
        {"order_id": 2**63},
        {"paid_total_minor": -1},
        {"payment_status": "REFUNDED"},
        {"currency": "CAD\x00"},
        {"delivered_at": "2026-11-20T12:00:00"},
        {"delivered_at": "0001-01-01T00:00:00+01:00"},
        {"assigned_user_id": str(UUID(int=0))},
    ],
)
def test_order_intake_rejects_invalid_facts_before_writing(client, monkeypatch, invalid_fields):
    monkeypatch.setenv("ORDER_ADMIN_USERNAME", "alice")
    payload = {"order_id": 9012, "assigned_username": "alice", **invalid_fields}
    assert client.post("/orders", json=payload).status_code == 422
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Order)) == 0


@pytest.mark.parametrize(
    "content, order_id, outcome, reasons, amount, reply",
    [
        (
            "  订单 1001 能退款吗？  ",
            1001,
            "ELIGIBLE",
            [],
            12999,
            "Order 1001 is eligible for a simulated refund of CAD 129.99.",
        ),
        (
            "Can order 1002 be refunded?",
            1002,
            "INELIGIBLE",
            ["WINDOW_EXPIRED"],
            None,
            "Order 1002 is not eligible for a simulated refund. The 30-day refund window has expired.",
        ),
        (
            "Can order 1003 be refunded?",
            1003,
            "NEEDS_INFORMATION",
            ["MISSING_DELIVERED_AT"],
            None,
            "More information is required to check order 1003. The delivery date is missing.",
        ),
        ("Can order 1005 be refunded?", 1005, "NOT_FOUND", ["ORDER_NOT_FOUND"], None, "Order not found."),
        ("Can order 9000 be refunded?", 9000, "NOT_FOUND", ["ORDER_NOT_FOUND"], None, "Order not found."),
    ],
)
def test_refund_check_via_message(client, content, order_id, outcome, reasons, amount, reply):
    """Verify the saved result, reply, owner isolation and duplicate receipt through normal routes.
    通过正常接口验证持久化结果、回复、归属隔离和重复提交回执。
    """
    seed_demo_orders("alice", "bob")
    conversation, payload, receipt = submit(client, content=content)
    assert run_once("refund-worker")
    messages_url = f"/conversations/{conversation}/messages"
    assert client.post(messages_url, json=payload).json() == receipt
    assert not run_once("refund-worker")
    assert client.get(f"/jobs/{receipt['job_id']}").json()["status"] == "SUCCEEDED"
    messages = client.get(messages_url).json()
    assert [message["content"] for message in messages] == [content, reply]
    assert messages[1]["reply_to_message_id"] == receipt["message_id"]
    assert "proposal" not in messages[0]
    assert "execution_id" not in messages[1]
    execution_id = messages[0]["execution_id"]
    response = client.get(f"/executions/{execution_id}")
    assert response.status_code == 200, response.text
    detail = response.json()
    checked_at = datetime.fromisoformat(detail.pop("checked_at"))
    assert detail == {
        "id": execution_id,
        "source_message_id": receipt["message_id"],
        "order_id": str(order_id),
        "outcome": outcome,
        "reason_codes": reasons,
        "refund_amount_minor": str(amount) if amount is not None else None,
        "currency": None if outcome == "NOT_FOUND" else "CAD",
        "policy_version": "DEMO-CAD-30D/v1",
        "status": "COMPLETED",
        "proposal_id": None,
        "expires_at": None,
        "revalidated_at": None,
        "invalidation_reason": None,
        "decision": None,
        "resume_job_status": None,
        "result": None,
    }
    with SessionLocal() as session:
        execution = session.scalars(select(Execution)).one()
        assert str(execution.id) == execution_id
        assert execution.checked_at == checked_at


def test_execution_detail_requires_conversation_owner(client):
    seed_demo_orders("alice", "bob")
    conversation, _, _ = submit(client, content="Can order 1001 be refunded?")
    assert run_once("refund-worker")
    history = client.get(f"/conversations/{conversation}/messages").json()
    url = f"/executions/{history[0]['execution_id']}"
    assert client.get(url).status_code == 200
    assert client.get(url, auth=None).status_code == 401

    bob = ("bob", "bob-test-password")
    forbidden = client.get(url, auth=bob)
    missing = client.get(f"/executions/{uuid4()}", auth=bob)
    assert forbidden.status_code == missing.status_code == 404
    assert forbidden.json() == missing.json() == {"detail": "Execution not found"}


@pytest.mark.parametrize(
    "age, outcome, reasons",
    [
        (timedelta(days=30), "ELIGIBLE", ()),
        (timedelta(days=30, seconds=1), "INELIGIBLE", ("WINDOW_EXPIRED",)),
        (timedelta(seconds=-1), "NEEDS_INFORMATION", ("INVALID_DELIVERED_AT",)),
    ],
)
def test_refund_window_uses_utc_instants(age, outcome, reasons):
    """Check the inclusive cutoff and reject a delivery time in the future.
    验证退款截止时刻包含边界，并拒绝将来的交付时间。
    """
    checked_at = datetime(2026, 11, 8, 16, tzinfo=UTC)
    order = Order(
        payment_status="PAID",
        fulfillment_status="DELIVERED",
        paid_total_minor=12999,
        currency="CAD",
        delivered_at=checked_at - age,
    )
    result = evaluate_refund_eligibility(order, checked_at)
    assert (result.outcome, result.reason_codes) == (outcome, reasons)


@pytest.mark.parametrize(
    "content",
    [
        "Can order 0 be refunded?",
        "Can order 9223372036854775808 be refunded?",
        "订单 １００１ 能退款吗？",
        "Quote this: Can order 1001 be refunded?",
    ],
)
def test_refund_request_requires_a_complete_valid_order_number(content):
    """Keep unrelated text and invalid identifiers on the normal chat path.
    将无关文本和无效编号留在普通聊天流程。
    """
    assert parse_refund_order_id(content) is None


@pytest.mark.parametrize(
    "content, order_id, outcome, reply",
    [
        (
            "Look up ticket 391",
            1001,
            "ELIGIBLE",
            "Ticket 391 is open. Order 1001 is eligible for a simulated refund of CAD 129.99.",
        ),
        (
            "查询工单 #392",
            1002,
            "INELIGIBLE",
            "Ticket 392 is open. Order 1002 is not eligible for a simulated refund. "
            "The 30-day refund window has expired.",
        ),
        (
            "Look up ticket 393",
            1003,
            "NEEDS_INFORMATION",
            "Ticket 393 is open. More information is required to check order 1003. The delivery date is missing.",
        ),
        ("Look up ticket 395", None, None, "Ticket not found."),
        ("Look up ticket 900", None, None, "Ticket not found."),
    ],
)
def test_ticket_lookup_via_message(client, content, order_id, outcome, reply):
    """Exercise ticket lookup and its persisted reply through the existing chat API.
    通过现有聊天接口验证工单查询及持久化回复。
    """
    seed_demo_orders("alice", "bob", with_tickets=True)
    conversation, payload, receipt = submit(client, content=content)
    assert run_once("ticket-worker")
    url = f"/conversations/{conversation}/messages"

    # Replaying the request must return the original receipt and leave one reply.
    # 重放请求应返回原有回执，并且只保留一条回复。
    assert client.post(url, json=payload).json() == receipt
    assert not run_once("ticket-worker")
    assert client.get(f"/jobs/{receipt['job_id']}").json()["status"] == "SUCCEEDED"
    assert [message["content"] for message in client.get(url).json()] == [content, reply]

    # Only a visible linked order yields a saved eligibility record.
    # 仅在关联订单可见时保存资格记录。
    with SessionLocal() as session:
        records = session.scalars(select(Execution)).all()
        assert [(record.requested_order_id, record.outcome) for record in records] == (
            [(order_id, outcome)] if order_id is not None else []
        )
        assert session.get(Ticket, 391).status == "OPEN"


@pytest.mark.parametrize("linked_order_id", [None, 1005])
def test_ticket_lookup_hides_inaccessible_order(client, accounts, linked_order_id):
    """Treat an inaccessible order like a missing link, without revealing its number.
    将无权访问的订单与未关联订单同等处理，并隐藏其编号。
    """
    seed_demo_orders("alice", "bob")
    with SessionLocal.begin() as session:
        session.add(Ticket(id=398, assigned_user_id=accounts[0], order_id=linked_order_id))
    conversation, _, _ = submit(client, content="Look up ticket 398")
    assert run_once("ticket-worker")
    messages = client.get(f"/conversations/{conversation}/messages").json()
    assert messages[-1]["content"] == (
        "Ticket 398 is open. More information is required. No accessible order is linked to this ticket."
    )
    with SessionLocal() as session:
        assert session.scalars(select(Execution)).first() is None


@pytest.mark.parametrize(
    "content",
    [
        "Look up ticket 0",
        "Look up ticket 9223372036854775808",
        "查询工单 ３９１",
        "Look up ticket 391 and 392",
        "Quote: Look up ticket 391",
    ],
)
def test_ticket_parser_requires_one_complete_valid_number(content):
    """Reject ambiguous, quoted, and out-of-range ticket requests.
    拒绝含歧义、引用或超出范围的工单查询。
    """
    assert parse_ticket_id(content) is None


def test_ticket_seed_preserves_status_and_rejects_relinking(accounts):
    """Allow repeated setup while preserving saved status and order links.
    允许重复初始化，同时保留已保存的状态与订单关联。
    """
    seed_demo_orders("alice", "bob", with_tickets=True)
    with SessionLocal.begin() as session:
        session.get(Ticket, 391).status = "RESOLVED"
    seed_demo_orders("alice", "bob", with_tickets=True)

    # Simulate a conflicting existing link without changing the assigned account.
    # 在保留原有归属的情况下模拟已有订单关联冲突。
    with SessionLocal.begin() as session:
        ticket = session.get(Ticket, 391)
        assert (ticket.assigned_user_id, ticket.order_id, ticket.status) == (accounts[0], 1001, "RESOLVED")
        ticket.order_id = 1002
    with pytest.raises(ValueError, match="different accounts or order links"):
        seed_demo_orders("alice", "bob", with_tickets=True)
    with SessionLocal() as session:
        assert session.get(Ticket, 391).order_id == 1002


def test_pending_proposal_restores_from_history(client):
    """Persist one proposal on its source message and protect it with conversation ownership.
    在来源消息上保存唯一方案，并通过会话归属保护读取权限。
    """
    seed_demo_orders("alice", "bob", with_tickets=True)
    conversation, payload, receipt = submit(client, content="处理工单 391，符合条件就准备退款")
    path = f"/conversations/{conversation}/messages"
    assert "proposal" not in client.get(path).json()[0]
    assert run_once("proposal-worker")

    # Re-read using an independent database connection, as a fresh page would.
    # 通过独立数据库连接重新读取，模拟新页面恢复会话。
    messages = client.get(path).json()
    assert len(messages) == 1
    assert messages[0]["id"] == receipt["message_id"]
    proposal = messages[0]["proposal"]
    engine.dispose()
    assert client.get(path).json() == messages
    assert client.post(path, json=payload).json() == receipt
    assert not run_once("proposal-worker")
    assert client.get(f"/jobs/{receipt['job_id']}").json()["status"] == "SUCCEEDED"
    assert client.get(path, auth=("bob", "bob-test-password")).status_code == 404

    assert proposal["status"] == "WAITING_FOR_APPROVAL"
    assert (proposal["ticket_id"], proposal["order_id"], proposal["refund_amount_minor"]) == (
        "391",
        "1001",
        "12999",
    )
    assert proposal["customer_reply"] == "Your order is eligible for a refund of CAD 129.99."
    assert "expected_order_facts" not in proposal
    with SessionLocal() as session:
        saved = session.scalars(select(ResolutionProposal)).one()
        assert str(saved.id) == proposal["id"]
        assert saved.expires_at == session.get(Execution, saved.execution_id).checked_at + timedelta(days=1)
        assert session.get(Ticket, 391).status == "OPEN"
        assert session.get(Order, 1001).paid_total_minor == 12999

    # A completed planning job must release the worker for a different conversation.
    # 方案准备待办完成后，worker 必须可以处理另一会话。
    other, _, _ = submit(client, content="Hello")
    assert run_once("proposal-worker")
    assert client.get(f"/conversations/{other}/messages").json()[-1]["content"] == "Message received."


@pytest.mark.parametrize(
    "ticket_id, reply_text",
    [(392, "window has expired"), (393, "delivery date is missing"), (395, "Ticket not found.")],
)
def test_prepare_refund_without_eligible_ticket_returns_reply(client, ticket_id, reply_text):
    """Return a safe explanation and leave no proposal when the request is blocked.
    请求无法继续时返回安全的原因说明，并且不创建方案。
    """
    seed_demo_orders("alice", "bob", with_tickets=True)
    conversation, _, _ = submit(client, content=f"Prepare a refund for ticket {ticket_id}")
    assert run_once("proposal-worker")
    rows = client.get(f"/conversations/{conversation}/messages").json()
    assert reply_text in rows[-1]["content"]
    assert all("proposal" not in row for row in rows)
    with SessionLocal() as session:
        assert session.scalars(select(ResolutionProposal)).first() is None


def test_structured_refund_action_preserves_agent_draft_and_uses_order_amount(client, accounts):
    """Exercise the same proposal handler with a validated structured draft.
    使用已校验的结构化草稿测试同一方案处理入口。
    """
    seed_demo_orders("alice", "bob", with_tickets=True)
    _, _, receipt = submit(client, content="Agent draft")
    draft = "  Your refund is eligible.\n感谢您的耐心。"
    action = PrepareRefund(ticket_id=391, customer_reply=draft)
    # Model-supplied facts must fail validation rather than override the policy calculation.
    # 模型提供的业务事实必须校验失败，不能覆盖后端政策计算。
    with pytest.raises(ValidationError):
        PrepareRefund.model_validate({"ticket_id": 391, "refund_amount_minor": 1})
    with SessionLocal.begin() as session:
        proposal = prepare_refund(session, UUID(receipt["message_id"]), accounts[0], action)
        assert isinstance(proposal, ResolutionProposal)
    with SessionLocal() as session:
        assert session.scalars(select(ResolutionProposal)).one().customer_reply == draft
        assert session.scalars(select(Execution)).one().refund_amount_minor == 12999


@pytest.mark.parametrize(
    "content, has_proposal",
    [
        ("Can order 1001 be refunded?", False),
        ("Look up ticket 391", False),
        ("Prepare a refund for ticket 391", True),
    ],
)
def test_refund_completion_rejects_stale_claim_and_rolls_back(client, content, has_proposal):
    """Keep the eligibility result, reply or proposal atomic across takeover and failure.
    验证接管或失败时，资格记录、回复或方案仍保持事务一致。
    """
    seed_demo_orders("alice", "bob", with_tickets=True)
    conversation, _, receipt = submit(client, content=content)
    old = claim_job("old-refund-worker")
    expire(old.job_id)
    new = claim_job("new-refund-worker")
    assert new.job_id == old.job_id and new.token != old.token
    with pytest.raises(LostLease):
        complete_job(old, "Message received.", check_refund_requests=True)

    def fail_final_update(_conn, _cursor, statement, _parameters, _context, _executemany):
        """Inject a failure after the result and reply have been flushed.
        在结果与回复已经写入事务后模拟最终更新失败。
        """
        if statement.startswith("UPDATE jobs"):
            raise SQLAlchemyError("simulated refund completion failure")

    event.listen(engine, "before_cursor_execute", fail_final_update)
    try:
        with pytest.raises(SQLAlchemyError):
            complete_job(new, "Message received.", check_refund_requests=True)
    finally:
        event.remove(engine, "before_cursor_execute", fail_final_update)

    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Execution)) == 0
        assert session.scalar(select(func.count()).select_from(ResolutionProposal)) == 0
        assert session.get(Conversation, conversation).next_message_seq == 2
        # The failed terminal write rolls back proposal or reply events and the reserved cursor.
        # 终态写入失败时，方案或回复事件与预留游标一起回滚。
        conversation_id = UUID(conversation)
        assert read_event_head(session, conversation_id) == 4
        assert [row.event_type for row in read_events(session, conversation_id)] == [
            "message.created",
            "job.status_changed",
            "job.status_changed",
            "job.status_changed",
        ]
    assert len(client.get(f"/conversations/{conversation}/messages").json()) == 1
    assert client.get(f"/jobs/{receipt['job_id']}").json()["status"] == "RUNNING"

    complete_job(new, "Message received.", check_refund_requests=True)
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Execution)) == 1
        assert session.scalar(select(func.count()).select_from(ResolutionProposal)) == int(has_proposal)
        outcome, job_event = read_events(session, UUID(conversation), after_seq=4)
        assert outcome.seq == 5
        assert outcome.event_type == ("proposal.created" if has_proposal else "message.created")
        assert job_event.payload["status"] == "SUCCEEDED"
    messages = client.get(f"/conversations/{conversation}/messages").json()
    assert len(messages) == (1 if has_proposal else 2)
    assert ("proposal" in messages[0]) == has_proposal
    assert client.get(f"/jobs/{receipt['job_id']}").json()["status"] == "SUCCEEDED"


def test_demo_seed_preserves_saved_facts_and_rejects_reassignment(accounts):
    """Allow repeated demo setup while protecting existing ownership and order facts.
    允许重复初始化演示数据，同时保护已有订单归属和内容。
    """
    seed_demo_orders("alice", "bob")
    with SessionLocal.begin() as session:
        order = session.get(Order, 1001)
        delivered_at = order.delivered_at
        order.paid_total_minor = 13001
    seed_demo_orders("alice", "bob")
    with pytest.raises(ValueError, match="already belong to different accounts"):
        seed_demo_orders("bob", "alice")
    with SessionLocal() as session:
        order = session.get(Order, 1001)
        assert order.assigned_user_id == accounts[0]
        assert order.paid_total_minor == 13001
        assert order.delivered_at == delivered_at
        assert session.scalar(select(func.count()).select_from(Order)) == 4


# English system defaults must not translate or reject valid Unicode user input.
# 英文系统默认内容不能改写或拒绝合法的 Unicode 用户输入。
def test_english_defaults_preserve_unicode_input(client):
    created = client.post("/conversations", json={}).json()
    assert created["title"] == "New conversation"
    titled = client.post("/conversations", json={"title": "  团队讨论 👋  "})
    assert titled.status_code == 201
    assert titled.json()["title"] == "团队讨论 👋"
    content = " \t你好，团队 👋\n "
    conversation, _, _ = submit(client, content=content, conversation=created["id"])
    assert run_once()
    messages = client.get(f"/conversations/{conversation}/messages").json()
    assert messages[0]["content"] == content
    assert messages[1]["content"] == "Message received."
    schema = client.get("/openapi.json").json()
    assert (
        schema["components"]["schemas"]["ConversationCreate"]["properties"]["title"]["default"]
        == "New conversation"
    )


# Upgrading an already-used database changes defaults without rewriting user history.
# 已使用数据库升级时只修改默认值，不重写用户历史。
def test_english_title_migration_preserves_existing_rows(client):
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    original = client.post("/conversations", json={"title": "团队讨论"}).json()
    command.downgrade(cfg, "0001_initial")
    with SessionLocal.begin() as session:
        # Read only a column present in the legacy schema, not the current User mapping.
        # 只查询旧结构已有的字段，不加载当前 User 模型新增的字段。
        owner_id = session.scalar(select(User.id).where(User.username == "alice"))
        legacy_id = uuid4()
        legacy_title = session.scalar(
            text("INSERT INTO conversations (id, user_id) VALUES (:id, :owner) RETURNING title"),
            {"id": legacy_id, "owner": owner_id},
        )
        assert legacy_title == "新对话"
    command.upgrade(cfg, "head")
    with SessionLocal.begin() as session:
        assert session.get(Conversation, original["id"]).title == "团队讨论"
        assert session.get(Conversation, legacy_id).title == "新对话"
        owner = session.scalar(select(User).where(User.username == "alice"))
        fresh = Conversation(user_id=owner.id)
        session.add(fresh)
        session.flush()
        assert fresh.title == "New conversation"


def test_duplicate_submission_and_conflicting_content(client):
    conversation, payload, receipt = submit(client)
    url = f"/conversations/{conversation}/messages"
    retry = client.post(url, json=payload)
    assert retry.status_code == 202 and retry.json() == receipt
    conflict = client.post(url, json={**payload, "content": "different"})
    assert conflict.status_code == 409
    assert conflict.json() == {
        "detail": "submission_key already used for different content",
        "code": "IDEMPOTENCY_CONFLICT",
    }
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 1
        assert session.scalar(select(func.count()).select_from(Message)) == 1
        assert session.get(Conversation, conversation).next_message_seq == 2
        assert read_event_head(session, UUID(conversation)) == 2


def test_openapi_describes_conflict_responses(client):
    schema = client.get("/openapi.json").json()
    for path in ("/conversations/{conversation_id}/messages", "/proposals/{proposal_id}/decision", "/orders"):
        response = schema["paths"][path]["post"]["responses"]["409"]
        assert response["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ConflictOut"
        }
    conflict = schema["components"]["schemas"]["ConflictOut"]
    assert set(conflict["required"]) == {"detail", "code"}
    assert set(conflict["properties"]["code"]["enum"]) == {
        "IDEMPOTENCY_CONFLICT",
        "CONVERSATION_BUSY",
        "PROPOSAL_EXPIRED",
        "DECISION_CONFLICT",
        "PROPOSAL_VERSION_CONFLICT",
        "PROPOSAL_NOT_PENDING",
        "ORDER_ID_CONFLICT",
    }


def test_concurrent_duplicate_requests_create_one_job(client):
    conversation = client.post("/conversations", json={}).json()["id"]
    payload = {"content": "hello", "submission_key": str(uuid4())}
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: client.post(f"/conversations/{conversation}/messages", json=payload), range(4))
        )
    assert all(response.status_code == 202 for response in results)
    assert len({response.json()["job_id"] for response in results}) == 1


def test_other_users_cannot_read_or_write_records(client):
    conversation, payload, receipt = submit(client)
    bob = ("bob", "bob-test-password")
    assert client.get(f"/conversations/{conversation}/messages", auth=bob).status_code == 404
    assert client.post(f"/conversations/{conversation}/messages", json=payload, auth=bob).status_code == 404
    assert client.get(f"/jobs/{receipt['job_id']}", auth=bob).status_code == 404
    assert client.get("/conversations", auth=bob).json() == []


@pytest.mark.parametrize("content", ["", " ", "\t\n", "\u3000"])
def test_blank_content_rejected(client, content):
    conversation = client.post("/conversations", json={}).json()["id"]
    response = client.post(
        f"/conversations/{conversation}/messages", json={"content": content, "submission_key": str(uuid4())}
    )
    assert response.status_code == 422


@pytest.mark.parametrize("field", ["title", "content"])
def test_nul_input_is_rejected_without_writes(client, field):
    conversation_id = None
    path = "/conversations"
    payload = {field: "你好\x00👋"}
    if field == "content":
        conversation_id = UUID(client.post(path, json={}).json()["id"])
        path = f"/conversations/{conversation_id}/messages"
        payload["submission_key"] = str(uuid4())

    response = client.post(path, json=payload)
    assert response.status_code == 422
    error = response.json()["detail"][0]
    assert error["loc"] == ["body", field]
    assert error["msg"] == f"Value error, {field} must not contain NUL characters"
    with SessionLocal() as session:
        expected_conversations = int(conversation_id is not None)
        for model in (Conversation, ConversationEventHead):
            assert session.scalar(select(func.count()).select_from(model)) == expected_conversations
        for model in (Message, Job, ConversationEvent):
            assert session.scalar(select(func.count()).select_from(model)) == 0
        if conversation_id is not None:
            assert session.get(Conversation, conversation_id).next_message_seq == 1
            assert read_event_head(session, conversation_id) == 0


def test_message_and_job_rollback_together(client):
    conversation = client.post("/conversations", json={}).json()["id"]

    def fail_job_insert(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.startswith("INSERT INTO jobs"):
            raise SQLAlchemyError("simulated job write failure")

    event.listen(engine, "before_cursor_execute", fail_job_insert)
    try:
        response = client.post(
            f"/conversations/{conversation}/messages",
            json={"content": "hello", "submission_key": str(uuid4())},
        )
        assert response.status_code == 503
    finally:
        event.remove(engine, "before_cursor_execute", fail_job_insert)
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Message)) == 0
        assert session.get(Conversation, conversation).next_message_seq == 1


def test_concurrent_workers_only_one_claims_work(client):
    submit(client)
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(claim_job, ["w1", "w2", "w3", "w4"]))
    assert len([claim for claim in claims if claim]) == 1


def test_expired_claim_recovered_and_old_worker_fenced(client):
    conversation, _, receipt = submit(client)
    old = claim_job("old")
    expire(old.job_id)
    new = claim_job("new")
    assert new.job_id == old.job_id and new.token != old.token
    with pytest.raises(LostLease):
        complete_job(old, "obsolete reply")
    complete_job(new, "replacement reply")
    messages = client.get(f"/conversations/{conversation}/messages").json()
    assert len(messages) == 2 and messages[-1]["content"] == "replacement reply"
    assert client.get(f"/jobs/{receipt['job_id']}").json()["attempts"] == 2


def test_reply_rolls_back_when_completion_update_fails(client):
    conversation, _, _ = submit(client)
    claim = claim_job("worker")

    def fail_final_update(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.startswith("UPDATE jobs"):
            raise SQLAlchemyError("simulated completion failure")

    event.listen(engine, "before_cursor_execute", fail_final_update)
    try:
        with pytest.raises(SQLAlchemyError):
            complete_job(claim, "must not persist")
    finally:
        event.remove(engine, "before_cursor_execute", fail_final_update)
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Message)) == 1
        assert session.get(Conversation, conversation).next_message_seq == 2
    complete_job(claim, "committed once")


def test_worker_failure_is_visible(client):
    _, _, receipt = submit(client)
    assert run_once(reply=" ")
    result = client.get(f"/jobs/{receipt['job_id']}").json()
    assert result["status"] == "FAILED" and "ValueError" in result["last_error"]


def test_interrupted_work_eventually_exhausts_claim_limit(client):
    _, _, receipt = submit(client)
    first = claim_job("old", max_attempts=1)
    expire(first.job_id)
    assert claim_job("new", max_attempts=1) is None
    assert client.get(f"/jobs/{receipt['job_id']}").json()["status"] == "FAILED"


def test_database_checks_reject_invalid_message_role(client):
    conversation = client.post("/conversations", json={}).json()["id"]
    with pytest.raises(IntegrityError), SessionLocal.begin() as session:
        session.add(Message(conversation_id=conversation, role="user", content="hello", seq=1))
        session.flush()  # User messages require a retry identifier.
        # 用户消息必须提供重试标识。


def test_reconnect_keeps_records(client):
    conversation, _, _ = submit(client)
    engine.dispose()
    assert client.get(f"/conversations/{conversation}/messages").json()[0]["content"] == "Hello"


def test_migration_matches_models_and_roundtrips():
    with engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM users")) == 0
