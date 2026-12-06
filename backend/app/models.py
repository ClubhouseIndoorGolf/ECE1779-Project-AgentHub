# Map application and demo data, with database constraints for local consistency.
# 映射应用与演示数据，并用数据库约束保证单条记录的一致性。

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Sequence,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


# Shared ORM metadata used to compare models with migrations.
# 用于对比模型与迁移的共用 ORM 元数据。
class Base(DeclarativeBase):
    pass


# An employee account that owns conversations, not a simulated business customer.
# 拥有会话的员工账号，不是模拟业务中的客户。
class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("username", name="uq_users_username"),
        UniqueConstraint("email", name="uq_users_email"),
        CheckConstraint(
            "username = lower(btrim(username)) AND username ~ '[^[:space:]]'", name="ck_users_username"
        ),
    )
    # Application-generated primary key.
    # 由应用生成的主键。
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # Unique normalized login name.
    # 唯一且经过规范化的登录名。
    username: Mapped[str] = mapped_column(Text)
    # Optional name shown to the user.
    # 可选的显示名称。
    display_name: Mapped[str | None] = mapped_column(Text)
    # Legacy accounts may omit email; it is contact information, not proof of ownership.
    # 旧账号可不填邮箱；邮箱仅作联系信息，不用于证明账号归属。
    email: Mapped[str | None] = mapped_column(Text)
    recovery_code_hash: Mapped[str | None] = mapped_column(Text)
    # Bootstrap records shared-account policy for all API replicas, independent of host settings.
    # 初始化将共享账号策略持久化，所有 API 副本无需主机配置即可读取。
    is_shared: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # Salted hash; never a plaintext password.
    # 加盐哈希，不是明文密码。
    password_hash: Mapped[str] = mapped_column(Text)
    # Disabled accounts cannot authenticate.
    # 停用账号不能通过身份验证。
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    # Creation time as a timezone-aware instant.
    # 包含时区语义的创建时间点。
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    # Last change time; application code updates it explicitly.
    # 最近修改时间，由应用显式更新。
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class AuthRateLimit(Base):
    """Share bounded authentication attempt counters across API replicas.
    在 API 副本间共享有时间限制的认证尝试计数。
    """

    __tablename__ = "auth_rate_limits"
    bucket: Mapped[str] = mapped_column(Text, primary_key=True)
    attempts: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class AuthSession(Base):
    """Store only token digests for browser sessions shared by all API replicas.
    仅保存浏览器会话令牌的摘要，供所有 API 副本共享。
    """

    __tablename__ = "auth_sessions"
    token_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    password_fingerprint: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


# A user-owned chat with a counter for allocating message order.
# 属于某个用户的聊天，并保存消息顺序号计数器。
class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint("next_message_seq > 0", name="ck_conversations_seq"),
        CheckConstraint("title ~ '[^[:space:]]'", name="ck_conversations_title"),
        Index("ix_conversations_user_updated", "user_id", text("updated_at DESC"), "id"),
    )
    # Application-generated primary key.
    # 由应用生成的主键。
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # Owner account; restrict deletion of referenced users.
    # 所属账号；禁止删除仍被引用的用户。
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    # User title or the English default for new conversations.
    # 用户设置的标题，或新会话的英文默认标题。
    title: Mapped[str] = mapped_column(Text, server_default=text("'New conversation'"))
    # Chat management never removes the business audit trail.
    # 会话管理不删除业务审计记录。
    is_pinned: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Next sequence number, allocated while holding the conversation lock.
    # 下一个顺序号，在持有会话锁时分配。
    next_message_seq: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    # Creation time as a timezone-aware instant.
    # 包含时区语义的创建时间点。
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    # Last change time; application code updates it explicitly.
    # 最近修改时间，由应用显式更新。
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


# A separate counter serializes event writers without locking the conversation row.
# 独立计数器使事件写入串行化，无须锁定会话行。
class ConversationEventHead(Base):
    __tablename__ = "conversation_event_heads"
    __table_args__ = (CheckConstraint("last_event_seq >= 0", name="ck_conversation_event_heads_seq"),)

    conversation_id: Mapped[UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="RESTRICT"), primary_key=True
    )
    last_event_seq: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))


# The composite key also supports ordered replay from an exclusive cursor.
# 复合主键也用于从不含起点的游标按序回放事件。
class ConversationEvent(Base):
    __tablename__ = "conversation_events"
    __table_args__ = (
        CheckConstraint("seq > 0", name="ck_conversation_events_seq"),
        CheckConstraint("event_type ~ '[^[:space:]]'", name="ck_conversation_events_type"),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_conversation_events_payload"),
    )

    # Reference the counter so inserts only take a foreign-key lock on the row already held by the writer.
    # 引用计数器，使插入事件时的外键锁仅落在写入方已锁定的记录上。
    conversation_id: Mapped[UUID] = mapped_column(
        ForeignKey("conversation_event_heads.conversation_id", ondelete="RESTRICT"), primary_key=True
    )
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_type: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )


# A user request or its single final assistant reply.
# 一条用户请求，或其唯一的最终系统回复。
class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("conversation_id", "seq", name="uq_messages_conversation_seq"),
        UniqueConstraint("conversation_id", "submission_key", name="uq_messages_submission"),
        UniqueConstraint("reply_to_message_id", name="uq_messages_reply"),
        CheckConstraint("seq > 0", name="ck_messages_seq"),
        CheckConstraint("content ~ '[^[:space:]]'", name="ck_messages_content"),
        CheckConstraint(
            "(role = 'user' AND submission_key IS NOT NULL AND reply_to_message_id IS NULL) OR "
            "(role = 'assistant' AND submission_key IS NULL AND reply_to_message_id IS NOT NULL)",
            name="ck_messages_role_fields",
        ),
    )
    # Application-generated primary key.
    # 由应用生成的主键。
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # Conversation containing this message.
    # 这条消息所属的会话。
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="RESTRICT"))
    # Only user and assistant roles are valid at this stage.
    # 本阶段仅允许 user 和 assistant 两种角色。
    role: Mapped[str] = mapped_column(Text)
    # Original text, including valid Unicode input.
    # 原始文本，允许合法的 Unicode 输入。
    content: Mapped[str] = mapped_column(Text)
    # Positive ordering number unique within a conversation.
    # 会话内唯一的正整数顺序号。
    seq: Mapped[int] = mapped_column(BigInteger)
    # Source user message; unique for a final reply.
    # 回复对应的用户消息；一条来源最多有一条最终回复。
    reply_to_message_id: Mapped[UUID | None] = mapped_column(ForeignKey("messages.id", ondelete="RESTRICT"))
    # Client retry identifier; null for assistant replies.
    # 客户端重试标识；系统回复时为空。
    submission_key: Mapped[UUID | None]
    # Creation time as a timezone-aware instant.
    # 包含时区语义的创建时间点。
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


# A durable processing item whose state and ownership fields must agree.
# 一项持久处理工作，其状态必须与领取字段保持一致。
class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("source_message_id", "kind", name="uq_jobs_source_kind"),
        CheckConstraint("kind IN ('PROCESS_MESSAGE', 'RESUME_EXECUTION')", name="ck_jobs_kind"),
        CheckConstraint("attempts >= 0", name="ck_jobs_attempts"),
        CheckConstraint("model_calls >= 0 AND tool_calls >= 0", name="ck_jobs_agent_budget"),
        CheckConstraint(
            "(status = 'QUEUED' AND lease_owner IS NULL AND lease_token IS NULL AND lease_expires_at IS NULL AND finished_at IS NULL) OR "
            "(status = 'RUNNING' AND lease_owner IS NOT NULL AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL AND started_at IS NOT NULL AND attempts >= 1 AND finished_at IS NULL) OR "
            "(status = 'SUCCEEDED' AND lease_owner IS NULL AND lease_token IS NULL AND lease_expires_at IS NULL AND started_at IS NOT NULL AND finished_at IS NOT NULL AND last_error IS NULL AND attempts >= 1) OR "
            "(status = 'FAILED' AND lease_owner IS NULL AND lease_token IS NULL AND lease_expires_at IS NULL AND started_at IS NOT NULL AND finished_at IS NOT NULL AND last_error ~ '[^[:space:]]' AND last_error IS NOT NULL AND attempts >= 1)",
            name="ck_jobs_state",
        ),
        Index("ix_jobs_ready", "status", "available_at", "created_at"),
        Index("ix_jobs_expired", "lease_expires_at", postgresql_where=text("status = 'RUNNING'")),
    )
    # Application-generated primary key.
    # 由应用生成的主键。
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # Each source message can have an initial job and one approved continuation.
    # 每条来源消息可以对应一个初始待办和一个获批后的恢复待办。
    source_message_id: Mapped[UUID] = mapped_column(ForeignKey("messages.id", ondelete="RESTRICT"))
    # The job kind determines whether to plan or apply a saved proposal.
    # 待办类型决定是处理消息，还是执行已保存的方案。
    kind: Mapped[str] = mapped_column(Text, server_default=text("'PROCESS_MESSAGE'"))
    # QUEUED, RUNNING, SUCCEEDED or FAILED.
    # 等待、处理中、成功或失败。
    status: Mapped[str] = mapped_column(Text, server_default=text("'QUEUED'"))
    # Number of claims, including recovery attempts.
    # 领取次数，包含接管重试。
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # Earliest time a queued job may be claimed.
    # 排队工作最早可以被领取的时间。
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    # Sanitized failure summary without credentials.
    # 不包含凭据的简化错误摘要。
    last_error: Mapped[str | None] = mapped_column(Text)
    # Creation time as a timezone-aware instant.
    # 包含时区语义的创建时间点。
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    # Last change time; application code updates it explicitly.
    # 最近修改时间，由应用显式更新。
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    # First claim time, retained across recovery attempts.
    # 首次领取时间，接管重试时保留。
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Completion time, null while queued or running.
    # 结束时间；排队或处理中为空。
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Identifier of the current worker instance.
    # 当前 worker 实例的标识。
    lease_owner: Mapped[str | None] = mapped_column(Text)
    # Fresh token per claim; old tokens cannot complete the job.
    # 每次领取生成新令牌，旧令牌不能完成工作。
    lease_token: Mapped[UUID | None]
    # Ownership deadline checked using live database time.
    # 使用数据库实时时间检查的领取截止时间。
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Reservations survive worker death; human approval uses a separate job.
    # 预算预留在 worker 退出后仍保留，人工审批使用独立待办。
    model_calls: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    tool_calls: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    agent_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentStep(Base):
    __tablename__ = "agent_steps"
    __table_args__ = (
        CheckConstraint("seq > 0", name="ck_agent_steps_seq"),
        CheckConstraint(
            "name IN ('reply', 'ask_clarification', 'lookup_ticket', 'check_refund', 'prepare_refund')",
            name="ck_agent_steps_name",
        ),
        CheckConstraint("jsonb_typeof(arguments) = 'object'", name="ck_agent_steps_arguments"),
        CheckConstraint(
            "(result IS NULL AND finished_at IS NULL) OR (result IS NOT NULL AND jsonb_typeof(result) = 'object' AND finished_at IS NOT NULL)",
            name="ck_agent_steps_result",
        ),
    )
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id", ondelete="RESTRICT"), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    arguments: Mapped[dict] = mapped_column(JSONB)
    result: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# A synthetic order visible only to the assigned employee account.
# 一笔仅对指派员工账号可见的模拟订单。
class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("id > 0", name="ck_orders_id"),
        CheckConstraint("payment_status IN ('PAID', 'UNPAID')", name="ck_orders_payment_status"),
        CheckConstraint(
            "fulfillment_status IN ('DELIVERED', 'NOT_DELIVERED')", name="ck_orders_fulfillment_status"
        ),
        Index("ix_orders_assignee_id", "assigned_user_id", "id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    assigned_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))

    # Nullable facts let demo orders represent incomplete records.
    # 业务字段允许为空，以便模拟资料不完整的订单。
    payment_status: Mapped[str | None] = mapped_column(Text)
    fulfillment_status: Mapped[str | None] = mapped_column(Text)
    paid_total_minor: Mapped[int | None] = mapped_column(BigInteger)
    currency: Mapped[str | None] = mapped_column(Text)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# A synthetic support ticket visible only to the assigned employee account.
# 一张仅对指派员工账号可见的模拟客服工单。
class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        CheckConstraint("id > 0", name="ck_tickets_id"),
        CheckConstraint("status IN ('OPEN', 'RESOLVED')", name="ck_tickets_status"),
        Index("ix_tickets_assignee_order_id", "assigned_user_id", "order_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    assigned_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    # An open ticket can be recorded before the associated order is known.
    # 尚未确认关联订单时，仍可登记一张打开的工单。
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'OPEN'"))


demo_record_ids = Sequence("demo_record_ids", start=100_000, metadata=Base.metadata)


class DemoOrderBatch(Base):
    __tablename__ = "demo_order_batches"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    submission_key: Mapped[UUID] = mapped_column(primary_key=True)
    order_ids: Mapped[list[int]] = mapped_column(ARRAY(BigInteger()))
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id", ondelete="RESTRICT"))


# A durable eligibility result for one source message, separate from job scheduling.
# 一条来源消息对应一份持久化资格结果，与待办调度状态分开保存。
class Execution(Base):
    __tablename__ = "executions"
    __table_args__ = (
        UniqueConstraint("source_message_id", name="uq_executions_source"),
        CheckConstraint("requested_order_id > 0", name="ck_executions_requested_order"),
        CheckConstraint(
            "outcome IN ('ELIGIBLE', 'INELIGIBLE', 'NEEDS_INFORMATION', 'NOT_FOUND')",
            name="ck_executions_outcome",
        ),
        CheckConstraint("jsonb_typeof(reason_codes) = 'array'", name="ck_executions_reasons"),
        CheckConstraint(
            "(outcome = 'ELIGIBLE' AND refund_amount_minor IS NOT NULL AND refund_amount_minor > 0 "
            "AND currency IS NOT NULL AND currency = 'CAD') OR "
            "(outcome <> 'ELIGIBLE' AND refund_amount_minor IS NULL)",
            name="ck_executions_refund_amount",
        ),
        CheckConstraint("outcome <> 'NOT_FOUND' OR currency IS NULL", name="ck_executions_not_found"),
        CheckConstraint(
            "status = 'COMPLETED' OR (outcome = 'ELIGIBLE' AND "
            "status IN ('WAITING_FOR_APPROVAL', 'APPROVED', 'REJECTED', 'INVALIDATED'))",
            name="ck_executions_status",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_message_id: Mapped[UUID] = mapped_column(ForeignKey("messages.id", ondelete="RESTRICT"))

    # Store the requested number even when no visible order matches it.
    # 即使没有可见订单匹配，也记录用户请求中的编号。
    requested_order_id: Mapped[int] = mapped_column(BigInteger)
    outcome: Mapped[str] = mapped_column(Text)
    reason_codes: Mapped[list[str]] = mapped_column(JSONB)
    refund_amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    currency: Mapped[str | None] = mapped_column(Text)
    policy_version: Mapped[str] = mapped_column(Text)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, server_default=text("'COMPLETED'"))
    revalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invalidation_reason: Mapped[str | None] = mapped_column(Text)


# A frozen refund proposal linked to its supporting eligibility result.
# 一份与退款资格记录关联的固定退款方案。
class ResolutionProposal(Base):
    __tablename__ = "resolution_proposals"
    __table_args__ = (
        UniqueConstraint("execution_id", name="uq_resolution_proposals_execution"),
        CheckConstraint("customer_reply ~ '[^[:space:]]'", name="ck_resolution_proposals_reply"),
        CheckConstraint("proposed_ticket_status = 'RESOLVED'", name="ck_resolution_proposals_ticket_status"),
        CheckConstraint(
            "jsonb_typeof(expected_order_facts) = 'object'", name="ck_resolution_proposals_facts"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    execution_id: Mapped[UUID] = mapped_column(ForeignKey("executions.id", ondelete="RESTRICT"))
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id", ondelete="RESTRICT"))
    customer_reply: Mapped[str] = mapped_column(Text)
    proposed_ticket_status: Mapped[str] = mapped_column(Text)
    # Keep the facts used for eligibility so execution can later detect stale proposals.
    # 保存资格判断所用的事实，供后续执行时识别过时方案。
    expected_order_facts: Mapped[dict] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# One immutable human decision and its original continuation receipt.
# 保存唯一的人类决定和对应的原始恢复回执。
class ProposalDecision(Base):
    __tablename__ = "proposal_decisions"
    __table_args__ = (
        CheckConstraint(
            "(decision = 'APPROVE' AND resume_job_id IS NOT NULL) OR "
            "(decision = 'REJECT' AND resume_job_id IS NULL)",
            name="ck_proposal_decisions_resume",
        ),
    )

    proposal_id: Mapped[UUID] = mapped_column(ForeignKey("resolution_proposals.id"), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    decision: Mapped[str] = mapped_column(Text)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resume_job_id: Mapped[UUID | None] = mapped_column(ForeignKey("jobs.id"), unique=True)


# A simulated refund and its customer reply share one atomic business record.
# 模拟退款和客户回复保存在同一条原子业务记录中。
class AppliedResolution(Base):
    __tablename__ = "applied_resolutions"
    __table_args__ = (
        CheckConstraint("refund_amount_minor > 0 AND currency = 'CAD'", name="ck_applied_resolutions_refund"),
        CheckConstraint("customer_reply ~ '[^[:space:]]'", name="ck_applied_resolutions_reply"),
    )

    # The immutable proposal UUID is the stable action key.
    # 不可修改的方案 UUID 同时作为稳定的动作去重标识。
    proposal_id: Mapped[UUID] = mapped_column(ForeignKey("proposal_decisions.proposal_id"), primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), unique=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), unique=True)
    refund_amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(Text)
    customer_reply: Mapped[str] = mapped_column(Text)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
