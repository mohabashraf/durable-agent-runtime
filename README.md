# Durable AI agent runtime

A runtime that drives customer-support AI agents (LLM → tools → LLM → reply) reliably across many worker processes:

- **No refund is ever paid twice**, even when a worker is killed mid-payment.
- **Refunds above a tenant's limit wait for a human.**
- **A customer who writes "never mind" while the agent works is heard** before the refund happens.
- **Replies stream to the client as they are written.**

Built for the Hams AI take-home. The fake LLM and the fake payment provider are part of the stack, so nothing costs money.

**Read first:** [docs/DESIGN.md](docs/DESIGN.md), the two-page design that answers the brief.

## Run it

Requires Docker (on a Mac, Colima or Docker Desktop). Nothing else runs on the host.

```bash
docker compose up -d --build
```

This starts Postgres, Redis, the API, 3 workers, the fake LLM, fake payments, Prometheus, Tempo, Loki, Alloy and Grafana, and seeds a demo tenant.

| Where | What |
| --- | --- |
| http://localhost:8000 | API (`X-Tenant-Id: demo`) |
| http://localhost:3000 | Grafana, dashboard "Agent runtime" (no login) |
| http://localhost:9090 | Prometheus |

## Try it

```bash
CONV=$(curl -s -X POST localhost:8000/conversations -H 'X-Tenant-Id: demo' | jq -r .id)

curl -s -X POST localhost:8000/conversations/$CONV/messages \
  -H 'X-Tenant-Id: demo' -H 'Content-Type: application/json' \
  -d '{"content": "Refund order #1001", "client_message_id": "m-1"}'
# -> {"run_id": "...", "trace_id": "...", ...}

curl -N localhost:8000/conversations/$CONV/stream -H 'X-Tenant-Id: demo'   # SSE reply
curl -s localhost:8000/conversations/$CONV -H 'X-Tenant-Id: demo' | jq     # messages + journal
```

Demo orders: `1001` ($80, refunded directly), `2002` ($500) and `2003` ($300) need approval (`GET /approvals?status=pending`, then `POST /approvals/{id}` with `{"decision": "approve"}`). Order `9001` belongs to tenant `other`.

**Postman:** import [`postman/agent-runtime.postman_collection.json`](postman/agent-runtime.postman_collection.json) with the `localhost` environment. There are 11 folders, one per area of the PRD, and each request names its test case and the Grafana panel to watch. To run it headless in Docker:

```bash
docker compose --profile postman run --rm newman
```

## Watch it

Open http://localhost:3000.
- **The dashboard** shows traffic, end-to-end latency (run p50/p95/p99, time to first token), LLM, payments and refunds, crash safety, recent traces and logs.
- **A dot on a latency graph** opens that run's trace.
- **A trace** shows the API request, every worker that touched the run (a crash appears as a failed attempt followed by a resumed one), each LLM call, policy decision, tool call and payment, and the provider side.
- **A span's log icon** shows that run's log lines, and **a log line's TraceID** opens its trace.

## Test it

```bash
docker compose run --rm tests                                  # 443 tests, 100% coverage gate
docker compose run --rm tests sh -c "ruff check . && ruff format --check ."   # PEP 8
```

**Chaos test (T32):** 200 conversations while workers are SIGKILLed, with faults in the LLM and payments and a failpoint that crashes workers right after a payment. It then audits the payment ledger and database against 10 guarantees.

```bash
docker compose -f docker-compose.yml -f docker-compose.chaos.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.chaos.yml run --build --rm chaos
```

## Repository

```
app/            api (FastAPI), worker (claiming, leases, loop, journal), agent (policy, prompt, clients)
services/       fake_llm (OpenAI-compatible), fake_payments (idempotency keys, failure modes)
chaos/          chaos test: traffic plan, Docker killer, runner, audit
observability/  Prometheus, Tempo, Loki, Alloy, Grafana provisioning and dashboard
postman/        collection builder, collection, environments
tests/          unit, integration (real Postgres and Redis), chaos
docs/           DESIGN (2 pages), PRD, ARCHITECTURE, DECISIONS, TEST_PLAN
```

| Document | Contents |
| --- | --- |
| [docs/DESIGN.md](docs/DESIGN.md) | The submission design document |
| [docs/PRD.md](docs/PRD.md) | Requirements FR1–FR11 and assumptions A1–A12 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, schema, loop, streaming, API, observability |
| [docs/DECISIONS.md](docs/DECISIONS.md) | 26 decisions with reasons, rejected alternatives and what drifted |
| [docs/TEST_PLAN.md](docs/TEST_PLAN.md) | 94 test cases traced to the PRD, all passing |
