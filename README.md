<!--
Final report skeleton for ECE1779 Fall 2026 (due December 5, 2026, 11:59 PM).
Rules: Markdown only, at most 5,000 words, screenshots must render on GitHub.
Remove every "TODO" block before submission. Detailed developer material lives in
docs/DEVELOPER_GUIDE.md; link to it rather than copying it here.
最终报告框架：提交前删除所有 TODO，正文不超过 5000 词。
-->

# AgentHub: Reliable AI-Assisted Refund Support on Docker Swarm

## Video Demo

[Watch the AgentHub video demo](https://drive.google.com/file/d/1ySaRzfhgkW7lm68LLGDEpiXfk6Qkcfvp/view?usp=sharing)

## Team Information

| Name | Student number | Preferred email |
| --- | --- | --- |
| Jinxi Hu | 1013561405 | jinxi.hu@mail.utoronto.ca |
| Shawn Chen | 1000297476 | shavvn.chen@mail.utoronto.ca |
| Chengxi Xiong | 1013879554 | chengxi.xiong@mail.utoronto.ca |
| Yuzhe Zou | 1013145972 | yuzhe.zou@mail.utoronto.ca |

## Motivation

A support agent answering a refund request needs the ticket, order history and refund policy before they can promise a customer a refund. For a small support team, even a routine request leaves two questions: who approved the amount, and did the refund actually go through? AgentHub keeps the proposed reply, staff decision and simulated execution result in the same conversation so the next person handling the ticket can see what happened.

## Objectives

We built one refund workflow from ticket lookup through human approval to a recorded outcome. Staff can leave the browser while a job runs and reopen the conversation to see its progress. The worker checks eligibility against business rules and rechecks the order before applying an approved refund. The cloud deployment runs the API and workers as separate services, with their shared state in PostgreSQL. On DigitalOcean we verified the persistent database Volume and exercised a rolling update and rollback. We also restored a real Spaces backup into an isolated database. [Cloud test results](docs/CLOUD_TEST_REPORT.md)

## Technical Stack

FastAPI serves both the browser client and its HTTP endpoints. A separate worker handles model calls and refund jobs so execution can continue after a browser disconnects. Both services use PostgreSQL for job coordination and saved results. [Technology choices](docs/TECH_STACK.md)

| Layer | Technology |
| --- | --- |
| Frontend | Plain HTML/JavaScript client served by FastAPI, live updates over SSE |
| API | Python 3.13, FastAPI, Pydantic, Uvicorn |
| Background execution | Independent Python worker with a PostgreSQL-backed job queue and leases |
| Database | PostgreSQL 17, SQLAlchemy 2, Alembic migrations |
| Model provider | Deterministic fixed-reply mode; optional OpenAI Responses API |
| Containers | Docker, Docker Compose for local development and testing |
| Orchestration | **Docker Swarm** on two DigitalOcean Droplets for its built-in load balancing and simpler configuration for our two-node cluster |
| Storage | DigitalOcean Block Storage Volume for PostgreSQL; private DigitalOcean Spaces for backups |
| Ingress and TLS | Caddy reverse proxy with automatic HTTPS |
| CI/CD | GitHub Actions, GHCR images, gated rolling Swarm deployment |
| Monitoring | DigitalOcean metrics agent and resource alerts; `deploy/scripts/monitor.py` health checks |

### Architecture

The API accepts messages and approval decisions. Workers claim jobs from PostgreSQL and record progress there. An API replica can read those events and send them to a connected browser, even if another replica handled the original request.

```mermaid
flowchart TD
    browser["Staff browser"] <-->|HTTPS requests and SSE| proxy["Caddy"]
    proxy <--> api["API replicas"]
    api <--> db["PostgreSQL"]
    worker["Worker replicas"] <-->|Claim jobs and save results| db
    db --- volume["DigitalOcean Block Storage"]
    db -->|Scheduled database dumps| spaces["Private Spaces bucket"]
    ci["GitHub Actions"] -->|Publish image| registry["GHCR"]
    registry -->|Swarm rollout| api
    registry -->|Swarm rollout| worker
```

## Features

### Core requirements

| Requirement | How AgentHub meets it | Evidence |
| --- | --- | --- |
| Docker and Docker Compose | Compose starts the database, migrations, account bootstrap, API and worker. A separate test database supports isolated backend tests. | [compose.yaml](compose.yaml), [backend/Dockerfile](backend/Dockerfile) |
| PostgreSQL with persistent storage | Conversations, approvals and refund results are stored in PostgreSQL on a persistent volume. Locally, data survives `docker compose down` and `up`. In the cloud, the data directory is on an attached DigitalOcean Volume, which the deployment check confirmed was mounted and in use. | [database reference](docs/BACKEND_DATABASE.md), [cloud test report §2.2](docs/CLOUD_TEST_REPORT.md) |
| Deployment on DigitalOcean | Two Droplets host the application. The cloud test verified public HTTPS access through Caddy. | [cloud deployment guide](docs/CLOUD_DEPLOYMENT.md) |
| Orchestration (Docker Swarm) | Swarm maintains two API replicas and two workers. The team exercised a rolling update and rollback on the two-node cluster. | [deploy/](deploy/) |
| Monitoring and alerts | Both Droplets report resource metrics. The team verified agent and alert configuration for CPU, memory and disk. Alert delivery was not exercised. | [cloud operations](docs/CLOUD_OPERATIONS.md#monitor-both-droplets) |

### Advanced features

| Advanced feature | Summary | Evidence |
| --- | --- | --- |
| Real-time functionality (SSE) | An open chat shows task progress and approval outcomes as they change. After a disconnect, the browser reconnects with its last event ID so the API can replay missed updates. The client ignores duplicate events and keeps older updates from overwriting a newer status. | [live updates](docs/LIVE_UPDATES.md) |
| CI/CD pipeline | GitHub Actions defines image publication to GHCR and a gated Swarm rollout. The cloud drill covered a rolling update and rollback of the running service. A GitHub-approved release of a new image digest remains unverified. | [.github/workflows/](.github/workflows/) |
| Automated backup and recovery | A scheduled job backs up PostgreSQL to private Spaces. A restore drill loaded a real backup into an isolated database. | [cloud operations](docs/CLOUD_OPERATIONS.md#daily-backup-contract) |
| Security enhancements | The API authenticates users and checks conversation ownership. Passwords are hashed, Caddy terminates HTTPS, and the Swarm services receive sensitive credentials through secrets. | [browser sessions](docs/BROWSER_SESSIONS.md) |
| External service integration | In OpenAI mode the worker uses the Responses API to interpret a request and select tools. Fixed mode runs the demo workflow locally without a provider key. | [cloud OpenAI setup](docs/CLOUD_OPENAI.md) |

### Application features

Staff can look up a ticket, check eligibility and ask for a refund proposal. The proposal shows the amount and a draft customer reply. Staff can reject it or approve it for execution. The worker records the outcome, and **Details** on the proposal card shows the applied amount or the recorded reason a proposal became invalid.

Staff can revisit, rename, pin or delete conversations. Message submissions carry an idempotency key so retrying a request does not create a second copy. Administrators can also record orders for employees through the API (`POST /orders`).

## User Guide

AgentHub runs in the browser at the [live URL](#deployment-information). Each employee signs in with their own account and sees only their own conversations, tickets and orders. In the deployed system the assistant uses OpenAI, so requests can be phrased naturally. In local fixed mode, use the example sentences shown below.

### Sign in and prepare demo data

**Sign in in one of two ways:**

- Click **Sign in to get started** and use the grader account: username `developer`, password `AgentHub-ApproveFlow#27!R8v3N6q`. Then click **Continue**.
- Or choose **Create account** from the sign-in dialog or **Demo Tools**. Enter a username, email address and a 12–128 character password containing at least one letter and one number. Save the recovery code shown once, then continue to sign in. No email is sent.

Use the lower-left account menu to change your password, replace your recovery code or log out. **Forgot password?** accepts your saved recovery code and issues a replacement after resetting the password. Existing passwords remain valid. See [account recovery](docs/BROWSER_SESSIONS.md) for details.

The shared grader account's credentials are managed by the operator: its menu offers logout, and self-service password changes and recovery are disabled. Create a personal account to use those features.

After you sign in, the header shows **Live updates** while the browser is connected.

**Create orders:** In **Demo Tools**, switch to **Create Orders**, choose 1, 10, 50 or 100 orders, and click **Create Orders**. Each batch includes a ticket that can be refunded, along with orders that cannot, such as orders past the 30-day window, unpaid or not delivered. Switch to **View Orders** to see all your orders. Click **Check refund** or **Try refund** next to an order, or **Try refund in chat** after creating a batch. AgentHub opens a new chat with the request filled in. Send it to start the job.

### Check and approve a refund

Ask in the chat, for example `Can order <order number> be refunded?` or `Prepare a refund for ticket <ticket number>`, or use the shortcuts above. While the assistant works, the chat shows **Working on it** and the steps it takes. For an ineligible order, the reply gives the reason. Tickets that belong to another employee are reported as not found.

A refund request produces a **Refund proposal** card with the refund amount and the **Proposed customer reply**. Its status is **Waiting for approval**.

- Click **Approve** to run the refund. The status changes to **Queued for execution**, then **Applying simulated refund**, then **Completed**, without a refresh. Other windows showing the same chat update at the same time.
- Click **Reject** to close the proposal without any change.

If the order changes before the refund runs, or the approval window expires, the card shows **No longer valid** and no refund is applied.

### View results and reconnect

Click **Details** on the card, or **Refund details** below a refund reply, to see the eligibility result, the decision, the amount applied, or why the proposal became invalid.

Closing the page, refreshing or losing the network does not stop work on the server. While disconnected, the header shows **Reconnecting…**. When the connection returns, the browser catches up on missed updates and shows each result once.

### Manage conversations

Use **Search chats** to find a conversation. From the chat actions menu you can **Rename**, **Pin** or **Unpin**, or **Delete** a chat.

## Development Guide

Full commands, API examples and troubleshooting are in the [developer guide](docs/DEVELOPER_GUIDE.md). This section gives the minimum steps to reproduce the system locally.

### Environment setup and configuration

Requirements: Git, a running Docker Engine, Docker Compose v2 with `--wait` support, and Python 3.10 or newer on the host for configuration initialization.

```bash
git clone https://github.com/RavenHu001/ECE1779-Project-AgentHub.git
cd ECE1779-Project-AgentHub
python3 scripts/init_env.py
docker compose config --quiet
```

`scripts/init_env.py` creates an ignored `.env` with random credentials. The default `REPLY_MODE=fixed` needs no API key. See [Worker baseline](docs/WORKER_BASELINE.md#enable-live-model-chat) to enable OpenAI.

| Setting | Local use |
| --- | --- |
| `REPLY_MODE` | Use `fixed` for the seeded refund demo or `openai` for model-assisted chat. |
| `BOOTSTRAP_USERNAME`, `BOOTSTRAP_PASSWORD` | Credentials used to create the initial account. |
| `API_BIND_HOST`, `API_PORT` | Set the listening address and port published by Compose. The defaults are `127.0.0.1` and `8000`. |

### Database initialization

Start the services from the repository root. The one-shot `migrate` service applies Alembic migrations, and `bootstrap` creates the initial account. On a fresh local project, create the two demo users and seed their tickets. Skip each account creation command if that user already exists.

```bash
docker compose up -d --build --wait
docker compose run --rm admin create-user alice
docker compose run --rm admin create-user bob
docker compose run --rm admin seed-demo-tickets alice bob
```

### Storage configuration

Local Compose stores PostgreSQL data in the named `postgres_data` volume. In Swarm, a placement constraint keeps PostgreSQL on the node with the mounted DigitalOcean Volume. Scheduled backups go to private Spaces so a database can be restored separately. [Volume setup](docs/CLOUD_DEPLOYMENT.md#persistent-digitalocean-volume)

### Local development and testing

Open <http://127.0.0.1:8000/> and sign in as Alice using the password set during account creation. In fixed mode, send `Prepare a refund for ticket 391`. On fresh demo data the proposal shows CAD 129.99. Open the same conversation in a second window using the same account and click **Approve** there. The first window should show **Completed** without a refresh. Click **Details** on the proposal card to check the amount applied. Re-seeding preserves completed refunds, so a subsequent request for ticket 391 reports that it is already resolved.

Run the API/worker smoke check against the running services, the backend suite against its isolated test database, and the offline browser tests with Node.js:

```bash
docker compose exec -T api python -m app.smoke
docker compose --profile test run --rm --build test
node --test backend/tests/test_chat_client.cjs
```

To check persistence on a local development project, save a conversation, run `docker compose down`, then run `docker compose up -d --wait` and reopen it. Keep the named volume during this check. [Manual test procedures](docs/MANUAL_TESTING.md)

## Deployment Information

- Live URL: https://201-79-149-128.sslip.io/
- Grader account: username `developer`, password `AgentHub-ApproveFlow#27!R8v3N6q`. Graders can also create their own account with **Demo Tools → Create Account**.
- Deployment guide: [cloud deployment](docs/CLOUD_DEPLOYMENT.md) and [cloud operations](docs/CLOUD_OPERATIONS.md)
- Test evidence: [cloud test report](docs/CLOUD_TEST_REPORT.md)

## AI Assistance & Verification Summary

We used ChatGPT to explore how to queue background work. It suggested a separate queue service. Given our expected workload, we kept job claiming in PostgreSQL to reduce operational overhead. Integration tests against isolated PostgreSQL verified worker recovery after interruption and confirmed that two approved proposals processed concurrently for the same order produced a single simulated refund. [Queue design and verification](ai-session.md#example-2-why-use-postgresql-for-the-job-queue)

Yuzhe used Codex to investigate a Swarm deployment that reported a worker error even though both replicas were later healthy. An offline regression test showed how an SSH probe could skip the second worker in the health check. That gave us a reproducible bug to fix, while the cause of the original cloud error remained uncertain. Yuzhe also checked the revised probe on the running cluster. [Cloud debugging discussion and evidence](ai-session.md#example-1-why-did-the-health-check-miss-the-second-worker)

Across the project, we used AI extensively to help triage issues, interpret errors, debug failures, draft test cases, and write boilerplate and routine implementation code. Team members set requirements and made design decisions, reviewed generated code, and used code review sessions to check correctness, security, and integration with existing components. We treated AI output as a draft, revised or rejected unsuitable suggestions, and verified changes with relevant tests and runtime checks. The team remained responsible for what was merged and delivered.

## Individual Contributions

| Member | Main responsibilities | Key contributions (PRs, files, tests) |
| --- | --- | --- |
| Jinxi Hu | Backend APIs and access control, PostgreSQL storage and job queue, refund approvals and order intake, server-side SSE, and integration testing. | Chat API and durable job queue ([initial implementation](https://github.com/RavenHu001/ECE1779-Project-AgentHub/commit/405365f)). Refund eligibility, approval, and saved outcomes ([#3](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/3), [#4](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/4), [#8](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/8), [#15](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/15)). Ordered SSE replay across API replicas ([#7](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/7)). Request validation, conflict codes, and idempotent order intake ([#12](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/12), [#20](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/20)). Worker and browser regression fixes ([#1](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/1), [#6](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/6), [#9](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/9), [#10](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/10)). |
| Shawn Chen | Agent execution and recovery, chat workspace, OpenAI integration, account security, and peer review | Built bounded model chat, worker lease renewal, and the chat workspace ([#1](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/1)). Added approval-gated agent tools, saved checkpoints, crash recovery, live activity, and conversation management, with regression tests and execution evaluation tools ([#9](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/9)). Enabled cloud OpenAI secrets and 24-hour browser sessions ([#17](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/17)). Added registration, recovery codes, password rules, and security tests ([#28](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/28)). Fixed deployment timeout checks ([#5](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/5)). Reviewed and verified refund, SSE, validation, and deployment changes ([#4](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/4), [#8](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/8), [#10](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/10), [#11](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/11), [#12](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/12), [#15](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/15), [#16](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/16)), identifying the deleted-chat race in #10. |
| Chengxi Xiong | Browser live updates, refund details, and browser tests | Connected the chat to SSE so progress and approval results appear without refreshing, resuming from the last saved event after a disconnect and ignoring duplicate or stale updates ([#6](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/6), [#10](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/10)). Built the refund details view, which shows the eligibility reasons, refund steps, applied amount, or why a proposal became invalid ([#10](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/10), [#16](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/16), [#24](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/24)). Added [browser client tests](backend/tests/test_chat_client.cjs) for expired sessions, late responses after switching chats, and refund details. |
| Yuzhe Zou | DigitalOcean deployment, storage, monitoring and release automation | Deployed the two-node Swarm with persistent PostgreSQL storage and fixed per-replica health checks. Added HTTPS, scheduled backups to private Spaces, verified an isolated database restore, and exercised a service update and rollback. Automated delivery after successful main-branch CI with an independent PR review gate. [Swarm setup (#5)](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/5), [health checks (#11)](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/11), [cloud operations (#13)](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/13), [delivery workflow (#19)](https://github.com/RavenHu001/ECE1779-Project-AgentHub/pull/19), [cloud test results](docs/CLOUD_TEST_REPORT.md) |

## Lessons Learned and Concluding Remarks

Building AgentHub taught us that agent reliability depends on the software around the model. We gave the model a limited set of tools, while application code enforced ownership, refund rules, approval requirements, and execution limits. Persisted steps and recovery tests helped us check what happened when work was interrupted. This made guidelines concrete and testable: a plausible response was insufficient evidence of a successful action, and the system needed a saved, authorized outcome. [Agent execution contract](docs/AGENT_EXECUTION.md)

A staff member clicking **Approve** and a worker finishing a refund are two separate events. Showing the refund as applied at approval time would give staff the wrong answer if the order changed before execution. The details view therefore uses the saved execution result. The same distinction matters after a disconnect: the browser replays missed events, ignores duplicates and prevents an older status from replacing a newer result. Our browser regression tests cover those timing cases. [Live update behavior](docs/LIVE_UPDATES.md)

Running two API and two worker replicas let Swarm update services one replica at a time, and the cloud drill returned both services to 2/2 after an update and rollback. PostgreSQL and the Swarm manager each run on a single node, so they remain points of failure. Restoring a real Spaces backup demonstrated a recovery path for the database. A useful next exercise is to measure how long that recovery takes before staff can resume processing tickets. [Cloud drills and limitations](docs/CLOUD_TEST_REPORT.md)

Working across the frontend, API, worker, and cloud deployment taught us to define shared contracts early and test their interactions. Event ordering, error responses, and release compatibility affected teammates' components as much as our own. AI assistance helped us explore designs and investigate failures, but we still had to challenge its assumptions, reproduce bugs, and review changes against project requirements. We learned to distinguish repeatable tests of execution rules from evaluation of a live model's decisions. The result is a working foundation for a narrow support workflow; broader agent capabilities would need equally explicit permissions, recovery behavior, and evidence of correctness. [AI-assisted decisions](ai-session.md) · [Evaluation scope](docs/evaluation/README.md)
