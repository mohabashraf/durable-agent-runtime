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
import logging
import os
import random
import time
import uuid
from dataclasses import dataclass

import asyncpg
from opentelemetry import trace
from redis.exceptions import RedisError

from app import metrics
from app.agent import tools
from app.agent.llm_client import LLMClient, LLMUnavailableError
from app.agent.payments_client import (
    PaymentRejectedError,
    PaymentsClient,
    PaymentUnavailableError,
)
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
from app.logs import run_context
from app.streaming import ReplyStream
from app.telemetry import context_from, exemplar, tracer
from app.worker import journal
from app.worker.journal import Step
from app.worker.lease import Claim, fenced

log = logging.getLogger(__name__)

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
    trace_context: dict | None = None  # from the creating request (D25)


class AgentLoop:
    def __init__(
        self,
        pool: asyncpg.Pool,
        settings: Settings,
        llm: LLMClient,
        payments: PaymentsClient,
        stream: ReplyStream,
        crash_after_tool_call=None,
        rng: random.Random | None = None,
    ):
        self.pool = pool
        self.stream = stream
        self.settings = settings
        self.llm = llm
        self.payments = payments
        self._crash = crash_after_tool_call or functools.partial(
            maybe_crash, settings.crash_after_tool_call, rng or random.Random()
        )

    async def drive(self, claim: Claim) -> None:
        run = await self._load_run(claim)
        # One trace per run: every worker that claims it, including one
        # resuming after a crash, continues the API request's trace.
        with tracer.start_as_current_span(
            "run", context=context_from(run.trace_context)
        ) as span:
            span.set_attribute("run.id", str(claim.run_id))
            span.set_attribute("run.epoch", claim.epoch)
            with run_context(str(claim.run_id)):
                await self._drive(claim, run)

    async def _drive(self, claim: Claim, run: RunContext) -> None:
        while True:
            steps = await journal.load_steps(self.pool, claim.run_id)
            live = [s for s in steps if s.status != "superseded"]
            last = live[-1] if live else None

            if last and last.status == "started":
                if last.kind == "llm":
                    if not await self._decide(claim, run, steps, last):
                        return
                elif last.kind == "approval":
                    if not await self._resume_approval(claim, run, steps):
                        return
                else:
                    await self._resume_tool(claim, run, last)
                continue

            seen = _seen_up_to(steps)
            if last and last.kind == "llm" and "text" in last.output:
                if not await self._reply_saved(claim, last.seq):
                    if await self._reply(claim, run, last):
                        return
                    continue
                # Reply saved, but messages arrived meanwhile (checkpoint
                # 3): take another turn for them.

            if check_step_budget(len(steps), self.settings.max_steps):
                await self._fail(claim, run, seen)
                return

            if last and last.kind == "llm" and "tool_call" in last.output:
                if not await self._act(claim, run, steps, last):
                    return
                continue

            failures = _consecutive_llm_failures(live)
            if failures >= self.settings.llm_max_attempts:
                await self._fail(claim, run, seen)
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
            "SELECT seq, role, content, run_id, step_seq FROM messages "
            "WHERE conversation_id = $1 ORDER BY seq",
            run.conversation_id,
        )
        prompt, newest = build_messages(
            [dict(m) for m in history], steps, run_id=claim.run_id
        )
        seq = resume.seq if resume else journal.next_seq(steps)
        if resume is None:
            async with fenced(self.pool, claim) as conn:
                await journal.insert_step(
                    conn, claim.run_id, seq, "llm", "started", {}, None, newest
                )
        # Text already shown for this step must be discarded if it is
        # regenerated: after a crash (resume) or a mid-stream retry.
        state = {"reset_first": resume is not None, "streamed": False}
        started = time.perf_counter()
        first_token = []

        async def on_token(text: str) -> None:
            if not first_token:
                first_token.append(True)
                metrics.LLM_TTFT.observe(
                    time.perf_counter() - started, exemplar=exemplar()
                )
            if state["reset_first"]:
                await self._emit("reset", claim.run_id, seq)
                state["reset_first"] = False
            state["streamed"] = True
            await self._emit("token", claim.run_id, seq, text)

        async def on_retry() -> None:
            metrics.LLM_RETRIES.inc()
            if state["streamed"]:
                state["reset_first"] = True
                state["streamed"] = False

        with tracer.start_as_current_span("llm.call") as span:
            span.set_attribute("llm.step", seq)
            span.set_attribute("llm.resumed", resume is not None)
            try:
                reply = await self.llm.complete(
                    prompt,
                    tool_specs(run.tenant.allowed_tools),
                    on_token=on_token,
                    on_retry=on_retry,
                )
            except LLMUnavailableError:
                outcome = "unavailable"
                reply = None
            else:
                outcome = "tool_call" if reply.tool_call else "text"
            span.set_attribute("llm.outcome", outcome)
            took = time.perf_counter() - started
            metrics.LLM_DURATION.labels(outcome).observe(
                took, exemplar=exemplar()
            )
            log.info(
                "llm call",
                extra={
                    "step": seq,
                    "outcome": outcome,
                    "duration_ms": round(took * 1000, 2),
                },
            )
        if reply is None:
            await self._fail(claim, run, newest)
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
            return await self._refund(
                claim, run, steps, decided, seq, step_input
            )

        decision = _evaluate(call["name"], call["arguments"], run.tenant, {})
        async with fenced(self.pool, claim) as conn:
            side_effect = call["name"] == "book_appointment"
            if side_effect and await self._superseded(
                conn, claim, run, decided
            ):
                return True
            if isinstance(decision, Rejected):
                output = decision.as_tool_result()
                metrics.TOOL_CALLS.labels(call["name"], "rejected").inc()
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
        started = time.perf_counter()
        with tracer.start_as_current_span(f"tool.{name}") as span:
            span.set_attribute("tool.step", seq)
            if name == "lookup_order":
                output = await tools.lookup_order(
                    conn, run.tenant.tenant_id, arguments["order_id"]
                )
            else:
                output = await tools.book_appointment(
                    conn,
                    claim.run_id,
                    seq,
                    run.tenant.tenant_id,
                    arguments["slot"],
                )
            outcome = "error" if "error" in output else "ok"
            span.set_attribute("tool.outcome", outcome)
            link = exemplar()
            log.info(
                "tool call",
                extra={"tool": name, "step": seq, "outcome": outcome},
            )
        metrics.TOOL_CALLS.labels(name, outcome).inc()
        metrics.TOOL_DURATION.labels(name).observe(
            time.perf_counter() - started, exemplar=link
        )
        return output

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
        decided: Step,
        seq: int,
        step_input: dict,
    ) -> bool:
        """Policy check and reservation under the order lock, then pay."""
        async with fenced(self.pool, claim) as conn:
            if await self._superseded(conn, claim, run, decided):
                return True
            facts = await tools.order_facts(conn, _looked_up_order_ids(steps))
            decision = _evaluate(
                "issue_refund", step_input["arguments"], run.tenant, facts
            )
            if isinstance(decision, Rejected):
                metrics.REFUNDS.labels("rejected_by_policy").inc()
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
            parked = isinstance(decision, NeedsApproval)
            if parked:
                waited = await self._park(
                    conn, claim, run, seq, step_input, decision
                )
            else:
                arguments = decision.arguments
                await _reserve(conn, claim, seq, step_input, arguments)
        if parked:
            metrics.REFUNDS.labels("parked").inc()
            log.info(
                "run parked for approval",
                extra={"step": seq, "amount": decision.amount},
            )
            _finished("waiting_approval", waited)
            await self._emit("end", claim.run_id, "waiting_approval")
            return False
        await self._pay(claim, seq, arguments)
        return True

    async def _resume_approval(
        self, claim: Claim, run: RunContext, steps: list[Step]
    ) -> bool:
        """Continue after a human decided (FR4). False if still pending.

        Approved does not mean "pay blindly": hours may have passed, so
        the customer may have changed their mind (checkpoint 2) and the
        order may have been refunded elsewhere. Policy runs again under
        the order lock; only the approval threshold is waived.
        """
        waiting = steps[-1]
        decided = next(
            s
            for s in reversed(steps)
            if s.kind == "llm" and s.seq < waiting.seq
        )
        seq = journal.next_seq(steps)
        tool_input = waiting.input
        async with fenced(self.pool, claim) as conn:
            status = await conn.fetchval(
                "SELECT status FROM approvals "
                "WHERE run_id = $1 AND step_seq = $2",
                claim.run_id,
                waiting.seq,
            )
            if status == "pending":
                await _wait_for_approval(conn, claim)
                return False
            if status == "rejected":
                metrics.REFUNDS.labels("rejected_by_human").inc()
                await journal.complete_step(
                    conn, claim.run_id, waiting.seq, {"decision": "rejected"}
                )
                await journal.insert_step(
                    conn,
                    claim.run_id,
                    seq,
                    "tool",
                    "completed",
                    tool_input,
                    {
                        "error": "a human reviewer rejected this refund",
                        "reason": "rejected_by_human",
                    },
                )
                return True
            if await self._superseded(conn, claim, run, decided):
                await journal.complete_step(
                    conn,
                    claim.run_id,
                    waiting.seq,
                    {"decision": "approved", "superseded": True},
                )
                return True
            await journal.complete_step(
                conn, claim.run_id, waiting.seq, {"decision": "approved"}
            )
            facts = await tools.order_facts(conn, _looked_up_order_ids(steps))
            decision = _evaluate(
                "issue_refund", tool_input["arguments"], run.tenant, facts
            )
            if isinstance(decision, Rejected):
                metrics.REFUNDS.labels("rejected_by_policy").inc()
                await journal.insert_step(
                    conn,
                    claim.run_id,
                    seq,
                    "tool",
                    "completed",
                    tool_input,
                    decision.as_tool_result(),
                )
                return True
            # Allowed, or NeedsApproval which the human just granted.
            arguments = decision.arguments
            await _reserve(conn, claim, seq, tool_input, arguments)
        await self._pay(claim, seq, arguments)
        return True

    async def _pay(self, claim: Claim, seq: int, arguments: dict) -> None:
        key = f"{claim.run_id}:{seq}"
        started = time.perf_counter()
        with tracer.start_as_current_span("payment.refund") as span:
            span.set_attribute("payment.idempotency_key", key)
            span.set_attribute("payment.order_id", arguments["order_id"])
            span.set_attribute("payment.amount", arguments["amount"])
            try:
                result = await self.payments.refund(
                    key, arguments["order_id"], arguments["amount"]
                )
            except PaymentRejectedError as exc:
                outcome, result, rejection = "rejected", None, exc
            except PaymentUnavailableError:
                _paid(span, "unavailable", started)
                raise
            else:
                outcome, rejection = "ok", None
            _paid(span, outcome, started)
        if rejection is not None:
            metrics.REFUNDS.labels("released").inc()
            exc = rejection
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
            metrics.REFUNDS.labels("issued").inc()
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
        return await _wait_for_approval(conn, claim)

    # --- endings -----------------------------------------------------------

    async def _reply(self, claim: Claim, run: RunContext, step: Step) -> bool:
        """Save the reply; complete the run unless messages arrived.

        Checkpoint 3 (A11). The conversation lock makes this take turns
        with the API inserting a message (D20): either the message is
        committed first and seen here, or the run completes first and
        the API starts a new run for it. Returns True if completed.
        """
        text = step.output["text"]
        with tracer.start_as_current_span("reply.save") as span:
            span.set_attribute("reply.step", step.seq)
            async with fenced(self.pool, claim) as conn:
                await _lock_conversation(conn, run)
                unseen = await _has_unseen(conn, run, step.seen_up_to)
                message_id = await _save_reply(
                    conn, claim, run, text, step.seq
                )
                if not unseen:
                    took = await _end_run(conn, claim, "completed")
            span.set_attribute("run.completed", not unseen)
            log.info(
                "reply saved",
                extra={"step": step.seq, "completed": not unseen},
            )
        if not unseen:
            _finished("completed", took)
        await self._emit("done", claim.run_id, step.seq, message_id, text)
        if not unseen:
            await self._emit("end", claim.run_id, "completed")
        return not unseen

    async def _fail(self, claim: Claim, run: RunContext, seen: int) -> None:
        """End the run with the canned reply (D6).

        Messages the run never saw are not dropped: a new run is queued
        for them in the same transaction.
        """
        async with fenced(self.pool, claim) as conn:
            await _lock_conversation(conn, run)
            message_id = await _save_reply(
                conn, claim, run, FAILURE_REPLY, None
            )
            took = await _end_run(conn, claim, "failed")
            if await _has_unseen(conn, run, seen):
                await conn.execute(
                    "INSERT INTO runs (id, conversation_id, status) "
                    "VALUES ($1, $2, 'queued')",
                    uuid.uuid4(),
                    run.conversation_id,
                )
        _finished("failed", took)
        await self._emit("done", claim.run_id, None, message_id, FAILURE_REPLY)
        await self._emit("end", claim.run_id, "failed")

    async def _emit(self, event: str, *args) -> None:
        """Best-effort stream event: Redis trouble never stops a run."""
        try:
            await getattr(self.stream, event)(*args)
        except RedisError as exc:
            metrics.STREAM_ERRORS.inc()
            log.warning("stream %s for run %s lost: %r", event, args[0], exc)

    async def _superseded(
        self,
        conn: asyncpg.Connection,
        claim: Claim,
        run: RunContext,
        decided: Step,
    ) -> bool:
        """Checkpoint 2 (A11): drop a side effect the customer overtook.

        Runs in the same transaction that would record the intent. A
        message committed before this check drops the decision; one
        committed after it arrives after the intent, so the action goes
        ahead and the LLM sees the message on its next turn. Both are
        correct, so no conversation lock is needed here (unlike
        checkpoint 3, where a missed message would never be answered).
        """
        if not await _has_unseen(conn, run, decided.seen_up_to):
            return False
        await journal.supersede_step(conn, claim.run_id, decided.seq)
        metrics.SUPERSEDED.inc()
        log.info("decision superseded", extra={"step": decided.seq})
        tracer_span = trace.get_current_span()
        tracer_span.add_event("decision superseded", {"step": decided.seq})
        return True

    async def _reply_saved(self, claim: Claim, step_seq: int) -> bool:
        return await self.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM messages "
            "WHERE run_id = $1 AND step_seq = $2)",
            claim.run_id,
            step_seq,
        )

    async def _load_run(self, claim: Claim) -> RunContext:
        row = await self.pool.fetchrow(
            "SELECT c.id AS conversation_id, t.id AS tenant_id, "
            "t.refund_approval_limit, t.allowed_tools, r.trace_context "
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
            trace_context=row["trace_context"],
        )


async def _reserve(conn, claim, seq, step_input, arguments) -> None:
    """Intent before effect (D3, D19): the started step and the reserved
    amount commit before the payment provider is called."""
    await journal.insert_step(
        conn, claim.run_id, seq, "tool", "started", step_input
    )
    await conn.execute(
        "INSERT INTO refunds (run_id, step_seq, order_id, amount, status) "
        "VALUES ($1, $2, $3, $4, 'reserved')",
        claim.run_id,
        seq,
        arguments["order_id"],
        arguments["amount"],
    )


async def _wait_for_approval(conn, claim) -> float:
    """Release the run so no worker holds it while a human decides.
    Returns seconds since the run was created."""
    return await conn.fetchval(
        "UPDATE runs SET status = 'waiting_approval', "
        "lease_owner = NULL, lease_expires_at = NULL, updated_at = now() "
        "WHERE id = $1 RETURNING extract(epoch FROM now() - created_at)",
        claim.run_id,
    )


async def _lock_conversation(conn: asyncpg.Connection, run) -> None:
    await conn.execute(
        "SELECT 1 FROM conversations WHERE id = $1 FOR UPDATE",
        run.conversation_id,
    )


async def _has_unseen(conn: asyncpg.Connection, run, seen_up_to) -> bool:
    """Any customer message newer than what the LLM saw?"""
    return await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM messages WHERE conversation_id = $1 "
        "AND role = 'customer' AND seq > $2)",
        run.conversation_id,
        seen_up_to or 0,
    )


async def _save_reply(conn, claim, run, text, step_seq) -> int:
    seq = await conn.fetchval(
        "UPDATE conversations SET last_seq = last_seq + 1 "
        "WHERE id = $1 RETURNING last_seq",
        run.conversation_id,
    )
    return await conn.fetchval(
        "INSERT INTO messages "
        "(conversation_id, seq, role, content, run_id, step_seq) "
        "VALUES ($1, $2, 'assistant', $3, $4, $5) RETURNING id",
        run.conversation_id,
        seq,
        text,
        claim.run_id,
        step_seq,
    )


async def _end_run(conn, claim, status: str) -> float:
    """End the run; returns seconds since it was created."""
    return await conn.fetchval(
        "UPDATE runs SET status = $2, lease_owner = NULL, "
        "lease_expires_at = NULL, updated_at = now() WHERE id = $1 "
        "RETURNING extract(epoch FROM now() - created_at)",
        claim.run_id,
        status,
    )


def _finished(status: str, seconds) -> None:
    log.info(
        "run finished",
        extra={"status": status, "seconds": round(float(seconds), 3)},
    )
    metrics.RUNS_FINISHED.labels(status).inc()
    metrics.RUN_DURATION.labels(status).observe(
        float(seconds), exemplar=exemplar()
    )


def _paid(span, outcome: str, started: float) -> None:
    span.set_attribute("payment.outcome", outcome)
    log.info(
        "payment",
        extra={
            "outcome": outcome,
            "idempotency_key": span.attributes["payment.idempotency_key"],
            "amount": span.attributes["payment.amount"],
        },
    )
    metrics.PAYMENT_DURATION.labels(outcome).observe(
        time.perf_counter() - started, exemplar=exemplar()
    )


def _evaluate(tool, raw_arguments, tenant, facts):
    """The policy check (D12), visible as its own span."""
    with tracer.start_as_current_span("policy.evaluate") as span:
        decision = evaluate(tool, raw_arguments, tenant, facts)
        span.set_attribute("policy.tool", tool)
        if isinstance(decision, Rejected):
            span.set_attribute("policy.decision", "rejected")
            span.set_attribute("policy.reason", decision.reason.value)
        elif isinstance(decision, NeedsApproval):
            span.set_attribute("policy.decision", "needs_approval")
        else:
            span.set_attribute("policy.decision", "allowed")
        log.info(
            "policy decision",
            extra={
                "tool": tool,
                "decision": span.attributes["policy.decision"],
                "reason": span.attributes.get("policy.reason"),
            },
        )
        return decision


def _seen_up_to(steps: list[Step]) -> int:
    """The newest message any LLM call of this run has seen."""
    return max(
        (s.seen_up_to or 0 for s in steps if s.kind == "llm"), default=0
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
