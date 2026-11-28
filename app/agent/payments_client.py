"""Client for the external payment API (D3, D15).

Every attempt for one refund carries the same Idempotency-Key, so a
retry after "paid but the answer was lost" returns the original refund
instead of paying again.
"""

import asyncio
import random

import httpx

from app.telemetry import current_carrier


class PaymentUnavailableError(Exception):
    """Transient: retry later with the same key."""


class PaymentRejectedError(Exception):
    """Permanent: the provider refused this refund."""


class PaymentsClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        max_attempts: int = 3,
        base_delay: float = 0.2,
        sleep=asyncio.sleep,
        rng: random.Random | None = None,
    ):
        self.http = http
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self._sleep = sleep
        self._rng = rng or random.Random()

    async def refund(
        self, idempotency_key: str, order_id: str, amount: int
    ) -> dict:
        reason = ""
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = await self.http.post(
                    "/refunds",
                    json={"order_id": order_id, "amount": amount},
                    headers={
                        "Idempotency-Key": idempotency_key,
                        **current_carrier(),  # traceparent (D25)
                    },
                )
            except httpx.TransportError as exc:
                reason = f"transport error: {exc!r}"
            else:
                if response.status_code < 300:
                    return response.json()
                if response.status_code < 500:
                    raise PaymentRejectedError(_error_text(response))
                reason = f"provider error {response.status_code}"
            if attempt < self.max_attempts:
                delay = self.base_delay * 2 ** (attempt - 1)
                await self._sleep(self._rng.uniform(0, delay))
        raise PaymentUnavailableError(
            f"payment provider unavailable after {self.max_attempts} "
            f"attempts ({reason})"
        )


def _error_text(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", response.text))
    except ValueError:
        return response.text
