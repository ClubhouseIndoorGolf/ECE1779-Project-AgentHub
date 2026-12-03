# Developer Documentation

Chinese-language explanations for the team are grouped under `zh-CN/`. Reviewers can use the English [setup guide](../DEVELOPER_GUIDE.md) and [database reference](../BACKEND_DATABASE.md) without reading these notes.

| Document | Scope |
| --- | --- |
| [Chinese setup and team guide](zh-CN/README.md) | Chinese companion to the current startup workflow |
| [Chinese code structure guide](zh-CN/CODE_STRUCTURE.md) | Source responsibilities and request processing explained in Chinese |
| [Chinese technology stack guide](zh-CN/TECH_STACK.md) | Current technologies, versions, roles and selection rationale |
| [Chinese manual testing guide](zh-CN/MANUAL_TESTING.md) | Manual cases and result records aligned with the English reviewer guide |
| [Read-only refund eligibility implementation guide](zh-CN/AGENTHUB_READ_ONLY_REFUND_CHECK.md) | Order data, worker integration, result persistence and acceptance cases |
| [Refund execution details](EXECUTION_DETAILS.md) | History lookup, ownership, approval and refund status, and local verification |
| [Chat request validation and conflict responses](REQUEST_ERROR_CODES.md) | NUL validation, public error codes, retry order, and expiration transactions |
| [Durable SSE replay development plan](zh-CN/AGENTHUB_DURABLE_SSE_REPLAY_PLAN.md) | Approval and execution events, cursor compatibility, implementation order and acceptance tests |
| [Application and data backend follow-up plan](zh-CN/AGENTHUB_APPLICATION_DATA_BACKLOG.md) | Jinxi Hu's browser and cloud acceptance tasks, optional API work, and completed backend scope |
| [Overall backend plan](zh-CN/AGENTHUB_BACKEND_PLAN.md) | Full proposed backend scope, including future cloud and business capabilities |
| [Initial development plan](zh-CN/AGENTHUB_BACKEND_INITIAL_DEVELOPMENT_PLAN.md) | The first development milestone and its acceptance criteria |
| [Initial database design](zh-CN/AGENTHUB_BACKEND_INITIAL_DATABASE_DESIGN.md) | Detailed explanation of the four initial tables |
| [Detailed v1 specification draft](zh-CN/AGENTHUB_BACKEND_V1_SPEC.md) | Broader technical suggestions; proposed policies, routes and authentication are not all implemented |

Use the executable code, applied migrations and English setup guide for current behavior. Preserve the distinction between implemented features and planning drafts when updating these documents. Keep code annotations bilingual and all runtime messages English.
