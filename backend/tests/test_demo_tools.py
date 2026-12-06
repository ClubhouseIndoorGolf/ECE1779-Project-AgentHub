"""Verify registration, account-scoped order discovery, and demo refunds.
验证注册、按账号查询订单和演示退款。
"""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal
from app.main import app
from app.models import Order, Ticket, User, demo_record_ids
from app.worker import run_once

HEADERS = {"X-AgentHub-Request": "1"}
BATCH_PATH = "/demo/order-batches"


def test_registration_then_login_keeps_privileged_names_reserved(monkeypatch):
    monkeypatch.setenv("BOOTSTRAP_USERNAME", "future-bootstrap")
    monkeypatch.setenv("ORDER_ADMIN_USERNAME", "future-admin")
    with TestClient(app, base_url="https://testserver") as browser:
        payload = {"username": " Demo.User ", "email": "demo@example.com", "password": "demo-test-password1"}
        assert browser.post("/auth/register", json=payload).status_code == 403
        for name in ("future-bootstrap", "Future-Admin"):
            reserved = browser.post("/auth/register", json={**payload, "username": name}, headers=HEADERS)
            assert reserved.status_code == 409
        response = browser.post("/auth/register", json=payload, headers=HEADERS)
        assert response.status_code == 201
        assert "HttpOnly" in response.headers["set-cookie"]
        assert "Secure" in response.headers["set-cookie"]
        assert response.json()["username"] == "demo.user"
        assert set(response.json()) == {"username", "recovery_code"}
        assert browser.get("/me").status_code == 401
        signed_in = browser.post(
            "/auth/login",
            json={"username": payload["username"], "password": payload["password"]},
            headers=HEADERS,
        )
        assert signed_in.status_code == 200
        assert browser.get("/me").json() == signed_in.json()
        assert browser.get("/orders").json() == {"orders": [], "next_before": None}

        duplicate = browser.post("/auth/register", json=payload, headers=HEADERS)
        assert duplicate.status_code == 409
        assert "set-cookie" not in duplicate.headers
        assert browser.get("/me").json() == signed_in.json()
        assert (
            browser.post(
                "/orders", json={"order_id": 9, "assigned_username": "demo.user"}, headers=HEADERS
            ).status_code
            == 403
        )
        with SessionLocal() as session:
            assert session.scalars(select(User.username)).all() == ["demo.user"]


def test_concurrent_batch_retries_and_paginated_order_ownership(client, accounts, monkeypatch):
    monkeypatch.setenv("ORDER_ADMIN_USERNAME", "bob")
    bob = ("bob", "bob-test-password")
    legacy_id = str(2**63 - 1)
    assert (
        client.post(
            "/orders", json={"order_id": int(legacy_id), "assigned_username": "alice"}, auth=bob
        ).status_code
        == 201
    )
    payload = {"count": 50, "submission_key": str(uuid4())}
    assert client.post(BATCH_PATH, json=payload, auth=None).status_code == 401
    assert client.get("/orders", auth=None).status_code == 401
    assert client.post(BATCH_PATH, json={**payload, "assigned_username": "bob"}).status_code == 422
    assert client.post(BATCH_PATH, json={**payload, "count": 101}).status_code == 422

    # Simulate an order number already used by an earlier administrator import.
    # 模拟管理员此前已导入下一笔待分配的订单号。
    with SessionLocal.begin() as session:
        occupied_id = session.scalar(select(demo_record_ids.next_value())) + 1
        session.add(Order(id=occupied_id, assigned_user_id=accounts[1]))
    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = [pool.submit(client.post, BATCH_PATH, json=payload) for _ in range(2)]
        responses = [write.result() for write in writes]
    assert sorted(response.status_code for response in responses) == [200, 201]
    receipt = responses[0].json()
    assert responses[1].json() == receipt
    assert len(set(receipt["order_ids"])) == 50
    assert str(occupied_id) not in receipt["order_ids"]
    conflict = client.post(BATCH_PATH, json={**payload, "count": 1})
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    alice_ids = []
    first = client.get("/orders?limit=20")
    assert first.headers["cache-control"] == "no-store"
    page = first.json()
    assert page["orders"][0]["order_id"] == legacy_id
    while True:
        alice_ids.extend(order["order_id"] for order in page["orders"])
        if not page["next_before"]:
            break
        page = client.get("/orders", params={"limit": 20, "before": page["next_before"]}).json()
    assert alice_ids == sorted([legacy_id, *receipt["order_ids"]], key=int, reverse=True)
    assert [order["order_id"] for order in client.get("/orders", auth=bob).json()["orders"]] == [
        str(occupied_id)
    ]
    with SessionLocal() as session:
        ticket = session.scalars(select(Ticket)).one()
        assert str(ticket.id) == receipt["ticket_id"]
        assert str(ticket.order_id) == receipt["order_ids"][0]
        assert ticket.assigned_user_id == accounts[0]


def test_generated_ticket_runs_through_chat_approval_and_updates_order_list(client):
    response = client.post(BATCH_PATH, json={"count": 1, "submission_key": str(uuid4())})
    assert response.status_code == 201
    receipt = response.json()
    order = client.get("/orders").json()["orders"][0]
    assert order["order_id"] == receipt["order_ids"][0]
    assert order["ticket_id"] == receipt["ticket_id"]
    assert order["paid_total_minor"] == "12999"
    assert order["refunded"] is False

    conversation = client.post("/conversations", json={}).json()["id"]
    path = f"/conversations/{conversation}/messages"
    message = {
        "content": f"Prepare a refund for ticket {receipt['ticket_id']}",
        "submission_key": str(uuid4()),
    }
    assert client.post(path, json=message).status_code == 202
    assert run_once("demo-planning-worker")
    proposal = client.get(path).json()[0]["proposal"]
    assert proposal["status"] == "WAITING_FOR_APPROVAL"
    approved = client.post(
        f"/proposals/{proposal['id']}/decision", json={"version": proposal["version"], "decision": "APPROVE"}
    )
    assert approved.status_code == 200
    assert run_once("demo-resolution-worker")
    assert client.get("/orders").json()["orders"][0]["refunded"] is True
