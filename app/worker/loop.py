"""The agent loop: LLM, policy, tools, until a reply (FR2, FR3, D10).

``drive()`` is re-entrant. It reads the journal, works out the next
thing to do, does it, records it, and repeats. A crash at any point
leaves a journal that the next worker continues from:

* a completed step is replayed from its recorded output, never redone;
* a started LLM call is simply asked again (no side effects);
* a started refund is re-sent with the same idempotency key (D3);
* a started booking is re-run; its primary key makes it a no-op.

Every write goes through ``fenced()``, so a worker that lost its lease
can't write anything (D11).
"""

import functools
import json
import os
import random
import uuid
from dataclasses import dataclass

import asyncpg

from app.agent import tools
from app.agent.llm_client import LLMClient, LLMUnavailableError
from app.agent.payments_client import PaymentRejectedError, PaymentsClient
from app.agent.policy import (
    LLM_FAILURE_REASONS,
    NeedsApproval,
    Rejected,
    TenantPolicy,
    check_step_budget,
    evaluate,
)
from app.agent.prompt import build_messages, tool_specs
from app.config import Settings
from app.worker import journal
from app.worker.journal import Step
from app.worker.lease import Claim, fenced

# Neutral on purpose: it must not contradict a refund already made (D6).
FAILURE_REPLY = (
    "Sorry, I couldn't finish handling your request right now. "
    "A team member will follow up with you shortly."
)


def maybe_crash(probability: float, rng: random.Random, exit=os._exit):
    """Test failpoint (D16): die instantly, like a power cut."""
    if rng.random() < probability:
        exit(1)


@dataclass(frozen=True)
class RunContext:
    conversation_id: uuid.UUID
    tenant: TenantPolicy


class AgentLoop:
    def __init__(
        self,
        pool: asyncpg.Pool,
        settings: Settings,
        llm: LLMClient,
        payments: PaymentsClient,
        crash_after_tool_call=None,
        rng: random.Random | None = None,
    ):
        self.pool = pool
        self.settings = settings
        self.llm = llm
        self.payments = payments
        self._crash = crash_after_tool_call or functools.partial(
            maybe_crash, settings.crash_after_tool_call, rng or random.Random()
        )

    async def drive(self, claim: Claim) -> None:
        run = await self._load_run(claim)
        while True:
            steps = await journal.load_steps(self.pool, claim.run_id)
            live = [s for s in steps if s.status != "superseded"]
            last = live[-1] if live else None

            if last and last.status == "started":
                if last.kind == "llm":
                    if not await self._decide(claim, run, steps, last):
                        return
                else:
                    await self._resume_tool(claim, run, last)
                continue

            if last and last.kind == "llm" and "text" in last.output:
                await self._finish(
                    claim, run, "completed", last.output["text"], last.seq
                )
                return

            if check_step_budget(len(steps), self.settings.max_steps):
                await self._fail(claim, run)
                return

            if last and last.kind == "llm":
                if not await self._act(claim, run, steps, last):
                    return
                continue

            failures = _consecutive_llm_failures(live)
            if failures >= self.settings.llm_max_attempts:
                await self._fail(claim, run)
                return
            if not await self._decide(claim, run, steps):
                return

    # --- LLM ---------------------------------------------------------------

    async def _decide(
        self,
        claim: Claim,
        run: RunContext,
        steps: list[Step],
        resume: Step | None = None,
    ) -> bool:
        """One LLM call, recorded. Returns False if the run ended."""
        history = await self.pool.fetch(
            "SELECT seq, role, content FROM messages "
            "WHERE conversation_id = $1 ORDER BY seq",
            run.conversation_id,
        )
        prompt, newest = build_messages([dict(m) for m in history], steps)
        seq = resume.seq if resume else journal.next_seq(steps)
        if resume is None:
            async with fenced(self.pool, claim) as conn:
                await journal.insert_step(
                    conn, claim.run_id, seq, "llm", "started", {}, None, newest
                )
        try:
            reply = await self.llm.complete(
                prompt, tool_specs(run.tenant.allowed_tools)
            )
        except LLMUnavailableError:
            await self._fail(claim, run)
            return False
        if reply.tool_call:
            call = reply.tool_call
            output = {
                "tool_call": {
                    "id": call.id,
                    "name": call.name,
                    "arguments": call.arguments,
                }
            }
        else:
            output = {"text": reply.text}
        async with fenced(self.pool, claim) as conn:
            await journal.complete_step(
                conn, claim.run_id, seq, output, newest
            )
        return True

    # --- tools -------------------------------------------------------------

    async def _act(
        self, claim: Claim, run: RunContext, steps: list[Step], decided: Step
    ) -> bool:
        """Carry out the tool call the LLM proposed. False if parked."""
        call = decided.output["tool_call"]
        seq = journal.next_seq(steps)
        step_input = {
            "tool_call_id": call["id"],
            "name": call["name"],
            "arguments": call["arguments"],
        }
        if call["name"] == "issue_refund":
            return await self._refund(claim, run, steps, seq, step_input)

        decision = evaluate(call["name"], call["arguments"], run.tenant, {})
        async with fenced(self.pool, claim) as conn:
            if isinstance(decision, Rejected):
                output = decision.as_tool_result()
            else:
                output = await self._local_tool(
                    conn, claim, run, seq, call["name"], decision.arguments
                )
            await journal.insert_step(
                conn,
                claim.run_id,
                seq,
                "tool",
                "completed",
                step_input,
                output,
            )
        return True

    async def _local_tool(self, conn, claim, run, seq, name, arguments):
        if name == "lookup_order":
            return await tools.lookup_order(
                conn, run.tenant.tenant_id, arguments["order_id"]
            )
        return await tools.book_appointment(
            conn, claim.run_id, seq, run.tenant.tenant_id, arguments["slot"]
        )

    async def _resume_tool(
        self, claim: Claim, run: RunContext, step: Step
    ) -> None:
        arguments = json.loads(step.input["arguments"])
        if step.input["name"] == "issue_refund":
            await self._pay(claim, step.seq, arguments)
            return
        async with fenced(self.pool, claim) as conn:
            output = await self._local_tool(
                conn, claim, run, step.seq, step.input["name"], arguments
            )
            await journal.complete_step(conn, claim.run_id, step.seq, output)

    async def _refund(
        self,
        claim: Claim,
        run: RunContext,
        steps: list[Step],
        seq: int,
        step_input: dict,
    ) -> bool:
        """Policy check and reservation under the order lock, then pay."""
        async with fenced(self.pool, claim) as conn:
            facts = await tools.order_facts(conn, _looked_up_order_ids(steps))
            decision = evaluate(
                "issue_refund", step_input["arguments"], run.tenant, facts
            )
            if isinstance(decision, Rejected):
                await journal.insert_step(
                    conn,
                    claim.run_id,
                    seq,
                    "tool",
                    "completed",
                    step_input,
                    decision.as_tool_result(),
                )
                return True
            if isinstance(decision, NeedsApproval):
                await self._park(conn, claim, run, seq, step_input, decision)
                return False
            arguments = decision.arguments
            # Intent before effect: the step and the reservation commit
            # before the provider is called (D3, D19).
            await journal.insert_step(
                conn, claim.run_id, seq, "tool", "started", step_input
            )
            await conn.execute(
                "INSERT INTO refunds "
                "(run_id, step_seq, order_id, amount, status) "
                "VALUES ($1, $2, $3, $4, 'reserved')",
                claim.run_id,
                seq,
                arguments["order_id"],
                arguments["amount"],
            )
        await self._pay(claim, seq, arguments)
        return True

    async def _pay(self, claim: Claim, seq: int, arguments: dict) -> None:
        key = f"{claim.run_id}:{seq}"
        try:
            result = await self.payments.refund(
                key, arguments["order_id"], arguments["amount"]
            )
        except PaymentRejectedError as exc:
            async with fenced(self.pool, claim) as conn:
                await _set_refund(conn, claim.run_id, seq, "released", None)
                await journal.complete_step(
                    conn, claim.run_id, seq, {"error": str(exc)}
                )
            return
        # A transient PaymentUnavailableError propagates: the run is left
        # for lease expiry and resumed with the same key.
        self._crash()  # the dangerous window (D16)
        async with fenced(self.pool, claim) as conn:
            await _set_refund(
                conn, claim.run_id, seq, "issued", result["refund_id"]
            )
            await journal.complete_step(
                conn,
                claim.run_id,
                seq,
                {
                    "refund_id": result["refund_id"],
                    "order_id": arguments["order_id"],
                    "amount": arguments["amount"],
                },
            )

    async def _park(self, conn, claim, run, seq, step_input, decision):
        """FR4: wait for a human without holding a worker."""
        await conn.execute(
            "INSERT INTO approvals "
            "(id, run_id, step_seq, tenant_id, order_id, amount, status) "
            "VALUES ($1, $2, $3, $4, $5, $6, 'pending')",
            uuid.uuid4(),
            claim.run_id,
            seq,
            run.tenant.tenant_id,
            decision.arguments["order_id"],
            decision.amount,
        )
        await journal.insert_step(
            conn, claim.run_id, seq, "approval", "started", step_input
        )
        await conn.execute(
            "UPDATE runs SET status = 'waiting_approval', "
            "lease_owner = NULL, lease_expires_at = NULL, updated_at = now() "
            "WHERE id = $1",
            claim.run_id,
        )

    # --- endings -----------------------------------------------------------

    async def _finish(
        self,
        claim: Claim,
        run: RunContext,
        status: str,
        text: str,
        step_seq: int | None,
    ) -> None:
        """Persist the reply and end the run in one transaction.

        The conversation lock makes this take turns with incoming
        customer messages (D20).
        """
        async with fenced(self.pool, claim) as conn:
            await conn.execute(
                "SELECT 1 FROM conversations WHERE id = $1 FOR UPDATE",
                run.conversation_id,
            )
            seq = await conn.fetchval(
                "UPDATE conversations SET last_seq = last_seq + 1 "
                "WHERE id = $1 RETURNING last_seq",
                run.conversation_id,
            )
            await conn.execute(
                "INSERT INTO messages "
                "(conversation_id, seq, role, content, run_id, step_seq) "
                "VALUES ($1, $2, 'assistant', $3, $4, $5)",
                run.conversation_id,
                seq,
                text,
                claim.run_id,
                step_seq,
            )
            await conn.execute(
                "UPDATE runs SET status = $2, lease_owner = NULL, "
                "lease_expires_at = NULL, updated_at = now() WHERE id = $1",
                claim.run_id,
                status,
            )

    async def _fail(self, claim: Claim, run: RunContext) -> None:
        await self._finish(claim, run, "failed", FAILURE_REPLY, None)

    async def _load_run(self, claim: Claim) -> RunContext:
        row = await self.pool.fetchrow(
            "SELECT c.id AS conversation_id, t.id AS tenant_id, "
            "t.refund_approval_limit, t.allowed_tools "
            "FROM runs r JOIN conversations c ON c.id = r.conversation_id "
            "JOIN tenants t ON t.id = c.tenant_id WHERE r.id = $1",
            claim.run_id,
        )
        return RunContext(
            conversation_id=row["conversation_id"],
            tenant=TenantPolicy(
                tenant_id=row["tenant_id"],
                refund_approval_limit=row["refund_approval_limit"],
                allowed_tools=frozenset(row["allowed_tools"]),
            ),
        )


async def _set_refund(conn, run_id, seq, status, payment_ref) -> None:
    await conn.execute(
        "UPDATE refunds SET status = $3, payment_ref = $4 "
        "WHERE run_id = $1 AND step_seq = $2",
        run_id,
        seq,
        status,
        payment_ref,
    )


def _looked_up_order_ids(steps: list[Step]) -> list[str]:
    """Orders found by a completed lookup_order step in this run."""
    return sorted(
        {
            step.output["order_id"]
            for step in steps
            if step.kind == "tool"
            and step.status == "completed"
            and step.input.get("name") == "lookup_order"
            and "order_id" in (step.output or {})
        }
    )


def _consecutive_llm_failures(steps: list[Step]) -> int:
    """Malformed tool calls in a row, read from the journal (A12)."""
    count = 0
    for step in reversed(steps):
        if step.kind == "llm":
            continue
        if (step.output or {}).get("reason") in LLM_FAILURE_REASONS:
            count += 1
            continue
        break
    return count
