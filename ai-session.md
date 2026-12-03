# AI Interaction Record

<!--
Include 2–4 representative interactions that show the team's judgment.
Prefer cases where AI output was wrong, incomplete, misleading or inapplicable
and we verified, modified or replaced it. No word limit. Remove TODO blocks before submission.
挑选 2–4 个能体现团队判断的交互，优先选 AI 出错或需要修改的例子。
-->

The [README](README.md#ai-assistance--verification-summary) summarizes how AI was used and how we verified correctness. This file records representative interactions in detail.

**Cloud deployment — Yuzhe Zou.** I used Codex to help debug deployment scripts for our two-node DigitalOcean cluster. I brought it observations from the running services and asked what could explain them and how I could test each explanation. I used offline tests to reproduce script behavior, then checked the parts that depended on the actual cluster before deciding whether to change the deployment.

## Example 1. Why did the health check miss the second worker?

**Question for Codex, paraphrased.** The deployment script stopped while listing worker tasks, but Swarm later showed both workers running. How could I tell whether a worker had failed or the script had failed to inspect it? I wanted to check that on the running cluster before deciding whether to repeat the deployment.

**What Codex helped investigate.** The shell loop read task IDs from standard input. An SSH command inside the loop inherited that input, so while checking the first container it could consume the second task ID. This explained how the checker could miss a healthy worker. The deployment error alone left other explanations open, including a temporary failure to list tasks.

**My decision and verification.** I kept the requirement that both containers pass inspection. The fix gave each probe an empty input stream and made the checker retry a failed read within the deadline. In the offline regression test, a stand-in for SSH deliberately reads all its input. The test checks which two container IDs were inspected, so a script that simply prints “2 healthy tasks” cannot pass. A second test checks that an unhealthy worker still causes the check to fail. [Health-check fix and regression tests (PR #11)]

I then ran the revised read-only check on the DigitalOcean manager. It counted one healthy PostgreSQL task, two API tasks and two worker tasks. That was enough to accept the checker fix. The original failure's cause remained unconfirmed, and this check did not exercise a fresh deployment.

## Example 2. Why use PostgreSQL for the job queue?

**Design question, paraphrased from the project proposal.** How should the API queue jobs so that a separate worker can process them and recover unfinished work after an interruption?

**What ChatGPT suggested.** Use a separate queue service to dispatch work to the worker. [Proposal discussion](docs/AgentHub_Project_Proposal.md#exploration-and-evaluation)

**Our decision.** We already needed PostgreSQL for conversations and refund records. With the workload we expected, keeping the queue there let us run one fewer service. PostgreSQL handles both application storage and job coordination. The API saves each user message and its job in the same transaction. Workers use row locks to claim jobs and can reclaim unfinished work once its lease expires. [Queue implementation and recovery](docs/DEVELOPMENT_HANDOFF.md#current-architecture)

**Verification.** The isolated PostgreSQL suite used real worker process kills to exercise recovery. A separate concurrency test processed two approved proposals for the same order in parallel. One completed, the other was invalidated, and PostgreSQL contained exactly one applied resolution. [Worker recovery results](docs/evaluation/README.md#recorded-local-verification) · [Refund concurrency test](backend/tests/test_resolution_workflow.py)
