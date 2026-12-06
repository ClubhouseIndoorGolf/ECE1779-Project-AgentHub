"""Upgrade either independently deployed schema without losing its saved records.
从任一独立部署的结构升级，保留已有记录。
"""

from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from app.db import SessionLocal
from app.event_store import EventToAppend, append_events, read_events
from app.models import AgentStep, Conversation, ConversationEventHead, DemoOrderBatch, Job, Message, User


@pytest.mark.parametrize("revision", ["0007_agent_steps", "0007_conversation_events"])
def test_upgrade_from_either_branch_preserves_records(accounts, revision):
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.downgrade(cfg, "0006_approved_resolutions")
    command.upgrade(cfg, revision)
    with SessionLocal.begin() as session:
        cid = uuid4()
        session.execute(
            text("INSERT INTO conversations (id, user_id) VALUES (:id, :owner)"),
            {"id": cid, "owner": accounts[0]},
        )
        if revision == "0007_agent_steps":
            source = Message(conversation_id=cid, seq=1, role="user", content="Hello", submission_key=uuid4())
            session.add(source)
            session.flush()
            job = Job(source_message_id=source.id, model_calls=1)
            session.add(job)
            session.flush()
            jid = job.id
            session.add(AgentStep(job_id=jid, seq=1, name="reply", arguments={"text": "Saved answer"}))
        else:
            session.add(ConversationEventHead(conversation_id=cid))
            append_events(session, cid, [EventToAppend("proposal.created", {"saved": True})])
    command.upgrade(cfg, "head")
    with SessionLocal() as session:
        assert session.scalars(text("SELECT version_num FROM alembic_version")).all() == [
            ScriptDirectory.from_config(cfg).get_current_head()
        ]
        assert session.get(Conversation, cid) is not None
        assert session.get(Conversation, cid).is_pinned is False
        assert session.get(Conversation, cid).deleted_at is None
        if revision == "0007_agent_steps":
            assert session.get(AgentStep, (jid, 1)).arguments == {"text": "Saved answer"}
            assert session.get(Job, jid).model_calls == 1
            assert session.get(ConversationEventHead, cid).last_event_seq == 0
        else:
            assert read_events(session, cid)[0].payload == {"saved": True}
            assert session.get(ConversationEventHead, cid).last_event_seq == 1


@pytest.mark.parametrize("revision", ["0011_account_recovery", "0011_demo_order_batches"])
def test_account_and_demo_migration_branches_preserve_saved_data(accounts, revision):
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.downgrade(cfg, "0010_browser_sessions")
    command.upgrade(cfg, revision)
    cid, batch_key = uuid4(), uuid4()
    try:
        with SessionLocal.begin() as session:
            session.execute(
                text("INSERT INTO conversations (id, user_id) VALUES (:id, :owner)"),
                {"id": cid, "owner": accounts[0]},
            )
            if revision == "0011_account_recovery":
                session.execute(
                    text(
                        "UPDATE users SET email = 'saved@example.com', recovery_code_hash = :code WHERE id = :id"
                    ),
                    {"code": "a" * 64, "id": accounts[0]},
                )
            else:
                session.execute(
                    text("INSERT INTO orders (id, assigned_user_id) VALUES (100001, :owner)"),
                    {"owner": accounts[0]},
                )
                session.execute(
                    text(
                        "INSERT INTO tickets (id, order_id, assigned_user_id) VALUES (100002, 100001, :owner)"
                    ),
                    {"owner": accounts[0]},
                )
                session.add(
                    DemoOrderBatch(
                        user_id=accounts[0], submission_key=batch_key, order_ids=[100001], ticket_id=100002
                    )
                )
    finally:
        command.upgrade(cfg, "head")
    with SessionLocal() as session:
        assert (
            session.scalar(text("SELECT version_num FROM alembic_version"))
            == ScriptDirectory.from_config(cfg).get_current_head()
        )
        assert session.get(Conversation, cid).user_id == accounts[0]
        if revision == "0011_account_recovery":
            user = session.get(User, accounts[0])
            assert user.email == "saved@example.com" and user.recovery_code_hash == "a" * 64
        else:
            batch = session.get(DemoOrderBatch, (accounts[0], batch_key))
            assert batch.order_ids == [100001] and batch.ticket_id == 100002
