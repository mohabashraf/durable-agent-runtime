"""Run the chaos test: traffic plus worker kills, then audit (FR6, T32).

1. Seed a tenant and orders for this batch.
2. Send every planned conversation (some write again mid-run) while a
   killer SIGKILLs random workers and approvals are decided as planned.
   The storm lasts ``storm_seconds`` from the start: sending takes
   seconds, the work happens afterwards, and that is when kills hurt.
3. Stop killing, wait until no run is active and nothing awaits a human.
4. Collect what the system recorded and audit it.
"""

import asyncio
import os
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field

import asyncpg
import httpx

from chaos.audit import AuditData, Report, audit
from chaos.scenario import APPROVAL_LIMIT, Conversation, orders_for, plan

TENANT = "chaos"
ACTIVE = ("queued", "running", "waiting_approval")


@dataclass(frozen=True)
class ChaosConfig:
    conversations: int = 200
    seed: int = 1
    batch: str = field(default_factory=lambda: uuid.uuid4().hex[:6])
    concurrency: int = 50
    kill_interval: float = 3.0
    storm_seconds: float = 30.0
    down_seconds: float = 1.5
    settle_timeout: float = 180.0
    poll_seconds: float = 0.5

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ChaosConfig":
        env = os.environ if env is None else env
        defaults = cls()
        return cls(
            conversations=int(
                env.get("CHAOS_CONVERSATIONS", defaults.conversations)
            ),
            seed=int(env.get("CHAOS_SEED", defaults.seed)),
            kill_interval=float(
                env.get("CHAOS_KILL_INTERVAL", defaults.kill_interval)
            ),
            storm_seconds=float(
                env.get("CHAOS_STORM_SECONDS", defaults.storm_seconds)
            ),
            settle_timeout=float(
                env.get("CHAOS_SETTLE_TIMEOUT", defaults.settle_timeout)
            ),
        )


async def run_chaos(
    config: ChaosConfig,
    api: httpx.AsyncClient,
    payments: httpx.AsyncClient,
    pool: asyncpg.Pool,
    killer=None,
) -> tuple[Report, dict]:
    started = time.monotonic()
    conversations = plan(config.conversations, config.seed, config.batch)
    totals = orders_for(conversations)
    await _seed(pool, totals)

    decisions: dict[str, str] = {}
    stop = asyncio.Event()
    decided = {"count": 0}
    background = [
        asyncio.create_task(
            _decide_approvals(api, pool, decisions, stop, decided, config)
        )
    ]
    if killer is not None:
        background.append(asyncio.create_task(_kill(killer, stop, config)))

    gate = asyncio.Semaphore(config.concurrency)
    conversation_ids = await asyncio.gather(
        *(_converse(api, c, gate, decisions) for c in conversations)
    )
    if killer is not None:
        storm_left = config.storm_seconds - (time.monotonic() - started)
        await asyncio.sleep(max(0.0, storm_left))
        background[1].cancel()  # stop the storm, let the system settle
    settled = await wait_quiet(
        pool, conversation_ids, config.settle_timeout, config.poll_seconds
    )
    stop.set()
    await asyncio.gather(*background, return_exceptions=True)

    data = await _collect(pool, payments, conversation_ids, totals)
    report = audit(data)
    stats = {
        "conversations": len(conversation_ids),
        "runs": len(data.runs),
        "refunds_paid": len({r["refund_id"] for r in data.ledger}),
        "approvals_decided": decided["count"],
        "kills": killer.kills if killer else 0,
        # Runs claimed more than once: resumed after a SIGKILL, a
        # failpoint exit, or an approval. Each resume replays the journal.
        "runs_reclaimed": await pool.fetchval(
            "SELECT count(*) FROM runs "
            "WHERE conversation_id = ANY($1::uuid[]) AND lease_epoch > 1",
            conversation_ids,
        ),
        "settled": settled,
        "seconds": round(time.monotonic() - started, 1),
    }
    return report, stats


async def wait_quiet(
    pool: asyncpg.Pool,
    conversation_ids: list,
    timeout: float,
    poll_seconds: float,
) -> bool:
    """True once nothing is active or pending twice in a row."""
    deadline = time.monotonic() + timeout
    quiet_polls = 0
    while time.monotonic() < deadline:
        busy = await pool.fetchval(
            "SELECT count(*) FROM runs "
            "WHERE conversation_id = ANY($1::uuid[]) "
            "AND status = ANY($2::text[])",
            conversation_ids,
            list(ACTIVE),
        )
        quiet_polls = quiet_polls + 1 if busy == 0 else 0
        if quiet_polls >= 2:
            return True
        await asyncio.sleep(poll_seconds)
    return False


async def _seed(pool: asyncpg.Pool, totals: dict[str, int]) -> None:
    await pool.execute(
        "INSERT INTO tenants (id, refund_approval_limit, allowed_tools) "
        "VALUES ($1, $2, "
        "        ARRAY['lookup_order', 'issue_refund', 'book_appointment']) "
        "ON CONFLICT (id) DO NOTHING",
        TENANT,
        APPROVAL_LIMIT,
    )
    await pool.executemany(
        "INSERT INTO orders (id, tenant_id, customer, total) "
        "VALUES ($1, $2, 'chaos customer', $3) ON CONFLICT (id) DO NOTHING",
        [(order_id, TENANT, total) for order_id, total in totals.items()],
    )


async def _converse(api, conversation: Conversation, gate, decisions) -> str:
    async with gate:
        conversation_id = (await api.post("/conversations")).json()["id"]
        if conversation.decision:
            decisions[conversation_id] = conversation.decision
        await _say(api, conversation_id, conversation.first_message)
    if conversation.follow_up:
        await asyncio.sleep(conversation.follow_up_after)
        async with gate:
            await _say(api, conversation_id, conversation.follow_up)
    return conversation_id


async def _say(api, conversation_id: str, text: str) -> None:
    response = await api.post(
        f"/conversations/{conversation_id}/messages",
        json={"content": text, "client_message_id": str(uuid.uuid4())},
    )
    response.raise_for_status()


async def _decide_approvals(api, pool, decisions, stop, decided, config):
    """Play the human reviewer, as each conversation's plan says."""
    while not stop.is_set():
        response = await api.get("/approvals", params={"status": "pending"})
        for approval in response.json()["approvals"]:
            conversation_id = str(
                await pool.fetchval(
                    "SELECT conversation_id FROM runs WHERE id = $1",
                    uuid.UUID(approval["run_id"]),
                )
            )
            decision = decisions.get(conversation_id, "approve")
            result = await api.post(
                f"/approvals/{approval['id']}", json={"decision": decision}
            )
            decided["count"] += result.status_code == 200
        await asyncio.sleep(config.poll_seconds)


async def _kill(killer, stop, config) -> None:
    while True:  # cancelled when the traffic is done
        await asyncio.sleep(config.kill_interval)
        await killer.kill_once(config.down_seconds)


async def _collect(pool, payments, conversation_ids, totals) -> AuditData:
    ids = conversation_ids
    in_batch = (
        "JOIN runs ru ON ru.id = x.run_id "
        "WHERE ru.conversation_id = ANY($1::uuid[])"
    )
    runs = await pool.fetch(
        "SELECT id::text, status, conversation_id::text FROM runs "
        "WHERE conversation_id = ANY($1::uuid[])",
        ids,
    )
    refunds = await pool.fetch(
        "SELECT x.run_id::text, x.step_seq, x.order_id, x.amount, x.status, "
        f"x.payment_ref FROM refunds x {in_batch}",
        ids,
    )
    reply_steps = await pool.fetch(
        "SELECT x.run_id::text, x.seq FROM run_steps x "
        f"{in_batch} AND x.kind = 'llm' AND x.status = 'completed' "
        "AND x.output ? 'text'",
        ids,
    )
    booking_steps = await pool.fetch(
        "SELECT x.run_id::text, x.seq FROM run_steps x "
        f"{in_batch} AND x.kind = 'tool' AND x.status = 'completed' "
        "AND x.input->>'name' = 'book_appointment' AND x.output ? 'booked'",
        ids,
    )
    appointments = await pool.fetch(
        f"SELECT x.run_id::text, x.step_seq FROM appointments x {in_batch}",
        ids,
    )
    replies = await pool.fetch(
        "SELECT run_id::text, step_seq FROM messages "
        "WHERE conversation_id = ANY($1::uuid[]) AND role = 'assistant'",
        ids,
    )
    last_roles = await pool.fetch(
        "SELECT DISTINCT ON (conversation_id) conversation_id::text, role "
        "FROM messages WHERE conversation_id = ANY($1::uuid[]) "
        "ORDER BY conversation_id, seq DESC",
        ids,
    )
    pending = await pool.fetchval(
        f"SELECT count(*) FROM approvals x {in_batch} "
        "AND x.status = 'pending'",
        ids,
    )
    ledger = (await payments.get("/ledger")).json()["refunds"]
    return AuditData(
        ledger=[r for r in ledger if r["order_id"] in totals],
        order_totals=totals,
        runs=[dict(r) for r in runs],
        refunds=[dict(r) for r in refunds],
        reply_steps=[tuple(r) for r in reply_steps],
        replies=[tuple(r) for r in replies],
        last_roles=dict(map(tuple, last_roles)),
        booking_steps=[tuple(r) for r in booking_steps],
        appointments=[tuple(r) for r in appointments],
        pending_approvals=pending,
    )
