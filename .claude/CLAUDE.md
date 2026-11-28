# Hams take-home — Durable AI Agent Runtime

The source of truth for scope and decisions is `docs/PRD.md`. Read it before changing behaviour.

## Hard rules from the brief

- **No agent or workflow frameworks.** Don't use LangChain, LangGraph, Temporal, Celery workflows, or anything that orchestrates or provides durable execution. The agent loop and the run state handling are written by hand.
- **No real LLM provider calls.** The runtime calls the fake LLM service over HTTP only.
- `docker compose up` must start everything: Postgres, Redis, api, worker ×3, fake-llm, fake-payments.
- The commit history is reviewed, so commit in small, meaningful steps.
- The author must explain and live-edit every line in the interview. Prefer plain, readable code over clever abstractions.

## Stack

Python 3.12, FastAPI, asyncpg (Postgres), redis-py asyncio (Redis Streams), httpx, pytest.

## Core invariants (don't break these)

1. **Postgres is the only source of truth.** The `runs` table is the queue (`FOR UPDATE SKIP LOCKED`). Redis carries only ephemeral token streams.
2. **Step journal.** Every LLM call and tool call is a `run_steps` row. Completed steps are replayed from their recorded output and never re-executed.
3. **Intent before effect.** A side-effecting tool step is committed as `started` *before* the external call. It is retried with the same `Idempotency-Key = {run_id}:{seq}`.
4. **Fencing.** Every claim increments `lease_epoch`, and every worker write includes `WHERE lease_epoch = :mine`.
5. **One active run per conversation** (partial unique index). New messages are picked up at checkpoints: before an LLM call, before a side-effecting tool (re-ask if newer messages exist), and before completing.
6. **Policy in code, not prompts.** Refund checks (order looked up in this run, same tenant, amount ≤ remaining, approval above the tenant limit) live in deterministic code.
7. **The persisted reply is exactly-once** (same transaction as the step completing). Streamed tokens are best-effort, with a `reset` event after a crash.

## Conventions

- **Follow PEP 8.** It's enforced by ruff (config in `pyproject.toml`): 79-character lines, snake_case functions and variables, CapWords classes, UPPER_CASE constants, and imports grouped stdlib / third-party / local. Run `ruff check --fix . && ruff format .` before every commit. CI fails on violations.
- Decisions live in `docs/DECISIONS.md`. A new design choice gets an entry (decision, why, rejected alternatives) in the same commit as the code.
- Money is integer minor units. Never use floats.
- Every worker DB write goes through the fenced helper. No raw UPDATEs on `runs` or `run_steps` outside it.
- Fault injection is controlled through env vars, so tests can turn it on and off.
