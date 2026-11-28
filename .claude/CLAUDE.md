# Hams take-home — Durable AI Agent Runtime

The source of truth for scope and decisions is `docs/PRD.md`. Read it before changing behaviour.

## Hard rules from the brief

- **No agent or workflow frameworks.** Don't use LangChain, LangGraph, Temporal, Celery workflows, or anything that orchestrates or provides durable execution. The agent loop and the run state handling are written by hand.
- **No real LLM provider calls.** The runtime calls the fake LLM service over HTTP only.
- `docker compose up` must start everything: Postgres, Redis, api, worker ×3, fake-llm, fake-payments.
- **Nothing runs on the host** (D22). No venv and no local pip/pytest/ruff. Docker engine is Colima (`colima start`).
  - Tests: `docker compose run --rm tests` (pytest + coverage gate)
  - One test: `docker compose run --rm tests pytest -q tests/unit/test_config.py`
  - Lint: `docker compose run --rm tests sh -c "ruff check --fix . && ruff format ."`
  - Stack: `docker compose up --build`
  - Postman (T89): `docker compose --profile postman run --rm newman`; regenerate with `docker compose run --rm tests python postman/build.py`
  - Grafana: http://localhost:3000 (dashboard "Agent runtime": metrics, exemplars, traces, logs); Prometheus :9090; Tempo :3200; Loki and Alloy internal
  - Chaos (T32): `docker compose -f docker-compose.yml -f docker-compose.chaos.yml up -d --build` then `... run --build --rm chaos`
- The commit history is reviewed, so commit in small, meaningful steps.
- The author must explain and live-edit every line in the interview. Prefer plain, readable code over clever abstractions.

## Stack

Python 3.12, FastAPI, asyncpg (Postgres), redis-py asyncio (Redis Streams), httpx, pytest. Images: `postgres:16.4-alpine`, `redis:7.2.5-alpine` (pinned).

## Core invariants (don't break these)

1. **Postgres is the only source of truth.** The `runs` table is the queue (`FOR UPDATE SKIP LOCKED`). Redis carries only ephemeral token streams.
2. **Step journal.** Every LLM call and tool call is a `run_steps` row. Completed steps are replayed from their recorded output and never re-executed.
3. **Intent before effect.** A side-effecting tool step is committed as `started` *before* the external call. It is retried with the same `Idempotency-Key = {run_id}:{seq}`.
4. **Fencing.** Every claim increments `lease_epoch`, and every worker write includes `WHERE lease_epoch = :mine`.
5. **One active run per conversation** (partial unique index). New messages are picked up at checkpoints: before an LLM call, before a side-effecting tool (re-ask if newer messages exist), and before completing.
6. **Policy in code, not prompts.** Refund checks (order looked up in this run, same tenant, amount ≤ remaining, approval above the tenant limit) live in deterministic code.
7. **The persisted reply is exactly-once** (same transaction as the step completing). Streamed tokens are best-effort, with a `reset` event after a crash.

## Testing: TDD, non-negotiable

- **Red, green, refactor.** Write the failing test first, run it and watch it fail for the right reason, then write the least code that passes, then refactor. No production code without a test that needed it.
- **The PRD drives the tests.** Every case lives in `docs/TEST_PLAN.md` with an ID (T01…). Name tests after the case (`test_t18_zombie_write_with_stale_epoch_is_rejected`). Tick the case in the same commit that makes it pass. A new requirement or edge case gets a new T-row first.
- **Coverage ≥ 90% line + branch**, enforced by `pytest --cov` (`fail_under` in `pyproject.toml`). Coverage is a floor. The matrix is the real definition of done.
- **Never mock Postgres or Redis** for claiming, leases, fencing, journal or streams. Test them against the real services from docker compose. Mock only at true external boundaries (fake LLM and fake payments HTTP) in unit tests.
- **Test the failure paths deliberately**: crashes between steps, stale epochs, 429s, timeouts, invalid JSON, boundaries (refund exactly at the limit). The happy path is the easy part.
- Tests are deterministic: seed randomness and inject clocks. No `sleep`-based assertions; poll with a timeout.
- **Timing needs real sockets.** `httpx.ASGITransport` buffers whole responses. Any test about *when* bytes arrive (streaming) must use `live_server()` from `tests/integration/agent_env.py`.
- **Prove a test can fail.** For a test guarding a race or invariant, remove the guard briefly and confirm the test goes red (mutation check). A test that passes either way protects nothing.

## Conventions

- **Follow PEP 8.** It's enforced by ruff (config in `pyproject.toml`): 79-character lines, snake_case functions and variables, CapWords classes, UPPER_CASE constants, and imports grouped stdlib / third-party / local. Run the lint command above (in Docker) before every commit. CI fails on violations.
- Decisions live in `docs/DECISIONS.md`. A new design choice gets an entry (decision, why, rejected alternatives) in the same commit as the code.
- Money is integer minor units. Never use floats.
- Every worker DB write goes through the fenced helper. No raw UPDATEs on `runs` or `run_steps` outside it.
- Fault injection is controlled through env vars, so tests can turn it on and off.
