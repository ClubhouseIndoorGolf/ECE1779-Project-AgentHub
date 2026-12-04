# Backend Database

The API and worker share one PostgreSQL database and coordinate through durable jobs. The chat tables support the simulated refund workflow described below. Alembic tracks applied revisions in `alembic_version`.

```mermaid
erDiagram
    users ||--o{ conversations : owns
    conversations ||--o{ messages : contains
    messages ||--o| jobs : creates
    messages o|--o| messages : replies_to
    conversations ||--|| conversation_event_heads : tracks
    conversation_event_heads ||--o{ conversation_events : orders
```

Every conversation has one account owner. User messages create processing jobs. A human approval can enqueue one continuation for the same user message. Each user message can have at most one final reply.

## Shared conventions

- Application record IDs and foreign keys use `UUID`. Simulated order numbers use positive `BIGINT` values.
- Timestamps use `TIMESTAMPTZ`; connections use UTC. Creation timestamps default to `now()`.
- `updated_at` defaults to `now()` on insertion and is explicitly changed by application code on updates.
- `TEXT` holds text, including Unicode user content. Public defaults and runtime messages are English.
- Foreign keys use `ON DELETE RESTRICT`. There are no hard-delete API endpoints.
- Account ownership is enforced by the API; an existing foreign-key target is not permission to access it.

The following tables describe the backend through migration `0007_conversation_events`. “Required” means `NOT NULL`. “Nullable” means SQL `NULL` is allowed.

## Users

| Field | PostgreSQL type | Nullability and default | Meaning |
| --- | --- | --- | --- |
| `id` | `UUID` | Required; application-generated | Primary key |
| `username` | `TEXT` | Required; unique | Normalized login name; the account CLI accepts 1–64 ASCII letters, digits, dots, hyphens or underscores |
| `display_name` | `TEXT` | Nullable | Optional display name |
| `password_hash` | `TEXT` | Required | Salted scrypt hash, never returned by the API |
| `is_active` | `BOOLEAN` | Required; `true` | Disabled accounts cannot authenticate |
| `created_at` | `TIMESTAMPTZ` | Required; `now()` | Account creation |
| `updated_at` | `TIMESTAMPTZ` | Required; `now()` | Last account change |

`username` is unique, lowercase, trimmed and nonblank. These accounts represent employees using AgentHub, not simulated business customers.

## Conversations

| Field | PostgreSQL type | Nullability and default | Meaning |
| --- | --- | --- | --- |
| `id` | `UUID` | Required; application-generated | Primary key |
| `user_id` | `UUID` | Required | Foreign key to the owning `users.id` |
| `title` | `TEXT` | Required; `New conversation` | Nonblank conversation title |
| `next_message_seq` | `BIGINT` | Required; `1` | Next positive sequence number to allocate |
| `created_at` | `TIMESTAMPTZ` | Required; `now()` | Conversation creation |
| `updated_at` | `TIMESTAMPTZ` | Required; `now()` | Last title or message change |

Each writer locks the conversation row before allocating a sequence number. Allocation, message insertion and the conversation update are committed together. An index on `(user_id, updated_at DESC, id)` supports listing an account's recent conversations.

## Messages

| Field | PostgreSQL type | Nullability and default | Meaning |
| --- | --- | --- | --- |
| `id` | `UUID` | Required; application-generated | Primary key |
| `conversation_id` | `UUID` | Required | Foreign key to `conversations.id` |
| `role` | `TEXT` | Required | `user` or `assistant` |
| `content` | `TEXT` | Required | Nonblank original text; API submissions accept up to 20,000 characters |
| `seq` | `BIGINT` | Required; positive | Order within the conversation |
| `reply_to_message_id` | `UUID` | Nullable by role | Self-referencing foreign key identifying the source user message |
| `submission_key` | `UUID` | Nullable by role | Caller-generated identifier for submission retries |
| `created_at` | `TIMESTAMPTZ` | Required; `now()` | Message insertion time |

A check constraint requires user messages to have a submission key and no reply target. Assistant messages must have a reply target and no submission key. The worker checks that the target is a user message in the same conversation.

Unique constraints enforce `(conversation_id, seq)`, `(conversation_id, submission_key)` and `reply_to_message_id`. Default PostgreSQL null handling allows multiple null keys. Repeating a submission key with identical text returns the original receipt; different text returns `409`.

Sequence order reflects insertion order, not guaranteed completion order for concurrent requests. Prompt configuration and tool results are not stored as chat messages in this milestone.

## Jobs

| Field | PostgreSQL type | Nullability and default | Meaning |
| --- | --- | --- | --- |
| `id` | `UUID` | Required; application-generated | Primary key |
| `source_message_id` | `UUID` | Required; unique with `kind` | Foreign key to the source `messages.id` |
| `kind` | `TEXT` | Required; defaults to `PROCESS_MESSAGE` | Initial message processing or `RESUME_EXECUTION` |
| `status` | `TEXT` | Required; `QUEUED` | `QUEUED`, `RUNNING`, `SUCCEEDED` or `FAILED` |
| `attempts` | `INTEGER` | Required; `0` | Nonnegative number of claims, including recovery attempts |
| `available_at` | `TIMESTAMPTZ` | Required; `now()` | Earliest claim time for queued work |
| `last_error` | `TEXT` | Nullable | Sanitized failure summary, cleared on success |
| `created_at` | `TIMESTAMPTZ` | Required; `now()` | Job insertion time |
| `updated_at` | `TIMESTAMPTZ` | Required; `now()` | Last job-state change |
| `started_at` | `TIMESTAMPTZ` | Nullable | First claim time, retained on recovery |
| `finished_at` | `TIMESTAMPTZ` | Nullable | Final success or failure time |
| `lease_owner` | `TEXT` | Nullable | Current worker instance identifier |
| `lease_token` | `UUID` | Nullable | New ownership token for each claim |
| `lease_expires_at` | `TIMESTAMPTZ` | Nullable | Deadline for the current claim |

State constraints require running jobs to have all three ownership fields, a start time and at least one attempt. Queued jobs have no ownership or finish time. Terminal states clear ownership and set a finish time; success clears the error, while failure requires an error summary.

An index on `(status, available_at, created_at)` supports ready-work selection. A partial index on `lease_expires_at` for running jobs supports expiration checks.

## Transaction and recovery behavior

1. The API checks ownership and locks the conversation. It atomically allocates a sequence number, inserts the user message and inserts its initial job. The source-message and kind constraint permits one job of each kind.
2. A worker locks a claimable row using `FOR UPDATE SKIP LOCKED`, increments attempts and assigns a new lease token. Expired running work can be reclaimed, subject to the configured attempt limit.
3. The worker saves the final reply, advances the conversation counter and marks the job successful in one transaction. A live-time ownership check is repeated before completion; failure rolls back the reply and sequence change as well.

The normal path is `QUEUED → RUNNING → SUCCEEDED`. Non-retryable processing exceptions become `FAILED`. Transient model failures requeue with a bounded delay. Interrupted work can be reclaimed after lease expiry; the defaults are a renewable 60-second lease and at most three claims. The worker serializes pending jobs within each conversation. These worker-baseline changes reuse the same four tables and constraints; see [Worker baseline](WORKER_BASELINE.md).

## Simulated refund data

- `orders` holds simulated orders assigned to individual users. The worker looks up an order by its number and the source conversation owner's ID.
- `tickets` holds account-scoped tickets and their optional links to orders.
- `executions` holds one eligibility result per source message, including the policy version and check time. Proposed actions carry an execution state.
- `resolution_proposals` holds the fixed proposal and the order facts used to prepare it. The planning job completes in the same transaction as proposal creation.
- `proposal_decisions` holds the deciding account, decision time, and original continuation receipt. Each proposal has at most one decision.
- `applied_resolutions` holds the simulated refund and customer reply. Unique order and ticket keys prevent duplicate application. The worker commits the result, ticket status, final chat reply, and continuation success together.

See [the demo setup](WORKER_BASELINE.md#read-only-refund-check) for sample data and how to run the check.

## Conversation event replay

| Table | Fields and constraints |
| --- | --- |
| `conversation_event_heads` | `conversation_id` is the primary key and references `conversations.id`. `last_event_seq` is a nonnegative `BIGINT` and starts at `0`. |
| `conversation_events` | The primary key is `(conversation_id, seq)`. `conversation_id` references the head row. `seq` is a positive `BIGINT`. Each row holds an `event_type`, a `JSONB` object `payload`, and `created_at` from `clock_timestamp()`. |

The API and worker flush pending business writes before locking the conversation's event head. They allocate and insert an ordered batch in the same transaction. If the transaction fails, the business changes, event rows and cursor advance roll back together. A worker checks its lease again after appending events, so a lease that expires while waiting for the event head cannot publish a result.

The first history page and its event cursor come from one PostgreSQL `REPEATABLE READ` snapshot. Each v2 stream reads committed events after that cursor in sequence order and can resume from any API replica connected to the same database. Event sequences are distinct from message sequences. [Live updates API](LIVE_UPDATES.md#durable-event-replay)

## Migration and review notes

`0001_initial` contains the historical initial DDL. `0002_english_defaults` changes only the default for future title inserts; existing titles and messages remain unchanged. The English default is also defined in the request schema and ORM model.

`0003_read_only_refund_check` creates orders and executions. `0004_read_only_ticket_lookup` adds tickets, and `0005_resolution_proposals` adds proposals. `0006_approved_resolutions` adds decisions and applied results, and changes job uniqueness to `(source_message_id, kind)`. Downgrading from `0006` requires a database without saved decisions or invalidations. See the [team guide](DEVELOPER_GUIDE.md) for migration commands and test isolation.

`0007_conversation_events` creates both event tables and initializes existing conversations at `v2:0`. Existing messages, proposals, decisions and refunds remain available through their business tables. The event log begins with writes from the updated API and worker. Stop old API and worker replicas before applying this migration, then start the updated replicas. Downgrading `0007` removes replay history and its counters while retaining the business data. [Deployment procedure](CLOUD_DEPLOYMENT.md#deployment-procedure)
