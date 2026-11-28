"""fake-payments: an external payment API we don't control (FR8, D15).

It honours Idempotency-Key like Stripe, and can be told to fail before
committing, or to commit and then fail, which is the case that makes
naive retries pay twice.
"""

import asyncio
import random
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from services.fake_payments.config import PaymentsConfig
from services.fake_payments.faults import Fault, choose_fault
from services.fake_payments.store import IdempotencyConflictError, RefundStore


class RefundRequest(BaseModel):
    order_id: str
    # Integer minor units only (A10): strict rejects 80.5 and "80".
    amount: Annotated[int, Field(strict=True, gt=0)]


def create_app(config: PaymentsConfig | None = None, sleep=asyncio.sleep):
    config = config or PaymentsConfig.from_env()
    rng = random.Random(config.seed)
    write_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = RefundStore(config.db_path)
        try:
            yield
        finally:
            app.state.store.close()

    app = FastAPI(title="fake-payments", lifespan=lifespan)

    @app.post("/refunds")
    async def create_refund(
        body: RefundRequest,
        idempotency_key: Annotated[
            str | None, Header(alias="Idempotency-Key")
        ] = None,
        x_fault: Annotated[str | None, Header()] = None,
    ) -> JSONResponse:
        if not idempotency_key:
            return _error(400, "Idempotency-Key header is required")
        try:
            fault = choose_fault(x_fault, config, rng)
        except ValueError as exc:
            return _error(400, str(exc))

        if config.latency_ms:
            await sleep(config.latency_ms / 1000)
        if fault is Fault.BEFORE_COMMIT:
            return _error(503, "payment provider unavailable")

        try:
            async with write_lock:
                refund, created = app.state.store.create_or_get(
                    idempotency_key, body.order_id, body.amount
                )
        except IdempotencyConflictError:
            return _error(409, "Idempotency-Key reused with different body")

        if fault is Fault.AFTER_COMMIT_500:
            return _error(500, "internal error")
        if fault is Fault.AFTER_COMMIT_HANG:
            await sleep(config.hang_seconds)
            return _error(500, "internal error")

        return JSONResponse(
            {k: refund[k] for k in ("refund_id", "order_id", "amount")}
            | {"status": refund["status"]},
            status_code=201,
            headers={"Idempotent-Replayed": "false" if created else "true"},
        )

    @app.get("/ledger")
    async def ledger() -> dict:
        return {"refunds": app.state.store.ledger()}

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    return app


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


app = create_app()
