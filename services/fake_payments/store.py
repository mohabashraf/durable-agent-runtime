"""SQLite ledger owned by fake-payments; the runtime never sees it."""

import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS refunds (
    refund_id        TEXT PRIMARY KEY,
    idempotency_key  TEXT NOT NULL UNIQUE,
    order_id         TEXT NOT NULL,
    amount           INTEGER NOT NULL,
    status           TEXT NOT NULL,
    created_at       TEXT NOT NULL
)
"""

_COLUMNS = (
    "refund_id",
    "idempotency_key",
    "order_id",
    "amount",
    "status",
    "created_at",
)


class IdempotencyConflictError(Exception):
    """The key was already used for a different request."""


class RefundStore:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        with self._conn:
            self._conn.execute(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def get(self, idempotency_key: str) -> dict | None:
        row = self._conn.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM refunds "
            "WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        return dict(zip(_COLUMNS, row)) if row else None

    def create_or_get(
        self, idempotency_key: str, order_id: str, amount: int
    ) -> tuple[dict, bool]:
        """Record a refund once per key. Returns (refund, created).

        The UNIQUE constraint is the real guard: it holds even if two
        processes race, unlike a "look up first, then insert" check.
        """
        refund = {
            "refund_id": f"re_{uuid.uuid4().hex[:16]}",
            "idempotency_key": idempotency_key,
            "order_id": order_id,
            "amount": amount,
            "status": "succeeded",
            "created_at": datetime.now(UTC).isoformat(),
        }
        try:
            with self._conn:
                self._conn.execute(
                    f"INSERT INTO refunds ({', '.join(_COLUMNS)}) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    tuple(refund[c] for c in _COLUMNS),
                )
        except sqlite3.IntegrityError:
            existing = self.get(idempotency_key)
            same_request = (existing["order_id"], existing["amount"]) == (
                order_id,
                amount,
            )
            if not same_request:
                raise IdempotencyConflictError(idempotency_key) from None
            return existing, False
        return refund, True

    def ledger(self) -> list[dict]:
        rows = self._conn.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM refunds ORDER BY rowid"
        ).fetchall()
        return [dict(zip(_COLUMNS, row)) for row in rows]
