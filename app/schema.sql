-- Applied on every startup; every statement is idempotent.
-- Money is always integer minor units (A10).

CREATE TABLE IF NOT EXISTS tenants (
    id                      text PRIMARY KEY,
    refund_approval_limit   bigint NOT NULL CHECK (refund_approval_limit >= 0),
    allowed_tools           text[] NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id          text PRIMARY KEY,
    tenant_id   text NOT NULL REFERENCES tenants,
    customer    text NOT NULL,
    total       bigint NOT NULL CHECK (total >= 0)
);

CREATE TABLE IF NOT EXISTS conversations (
    id          uuid PRIMARY KEY,
    tenant_id   text NOT NULL REFERENCES tenants,
    -- Per-conversation message counter, bumped under the row lock (D18).
    last_seq    bigint NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS runs (
    id                  uuid PRIMARY KEY,
    conversation_id     uuid NOT NULL REFERENCES conversations,
    status              text NOT NULL CHECK (status IN (
        'queued', 'running', 'waiting_approval', 'completed', 'failed'
    )),
    lease_owner         text,
    lease_expires_at    timestamptz,
    lease_epoch         bigint NOT NULL DEFAULT 0,      -- fencing (D11)
    trace_context       jsonb,          -- W3C context of the creating request (D25)
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now()
);

-- At most one active run per conversation (A3, A11).
CREATE UNIQUE INDEX IF NOT EXISTS one_active_run ON runs (conversation_id)
    WHERE status IN ('queued', 'running', 'waiting_approval');
CREATE INDEX IF NOT EXISTS runs_claimable ON runs (status, lease_expires_at);
-- Databases created before D25 get the column too.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS trace_context jsonb;

CREATE TABLE IF NOT EXISTS messages (
    id                  bigserial PRIMARY KEY,
    conversation_id     uuid NOT NULL REFERENCES conversations,
    seq                 bigint NOT NULL,
    role                text NOT NULL CHECK (role IN ('customer', 'assistant')),
    content             text NOT NULL,
    client_message_id   text,
    run_id              uuid REFERENCES runs,
    step_seq            int,
    created_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (conversation_id, seq),
    UNIQUE (conversation_id, client_message_id),   -- dedupe (A7)
    UNIQUE (run_id, step_seq)                       -- one reply per step
);

CREATE TABLE IF NOT EXISTS run_steps (
    run_id          uuid NOT NULL REFERENCES runs,
    seq             int NOT NULL,
    kind            text NOT NULL CHECK (kind IN ('llm', 'tool', 'approval')),
    status          text NOT NULL CHECK (status IN (
        'started', 'completed', 'failed', 'superseded'
    )),
    input           jsonb NOT NULL,
    output          jsonb,
    seen_up_to      bigint,                         -- A11 guard
    created_at      timestamptz NOT NULL DEFAULT now(),
    completed_at    timestamptz,
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS approvals (
    id          uuid PRIMARY KEY,
    run_id      uuid NOT NULL REFERENCES runs,
    step_seq    int NOT NULL,
    tenant_id   text NOT NULL REFERENCES tenants,
    order_id    text NOT NULL,
    amount      bigint NOT NULL CHECK (amount > 0),
    status      text NOT NULL CHECK (status IN (
        'pending', 'approved', 'rejected'
    )),
    created_at  timestamptz NOT NULL DEFAULT now(),
    decided_at  timestamptz,
    UNIQUE (run_id, step_seq)
);

CREATE TABLE IF NOT EXISTS refunds (
    run_id          uuid NOT NULL REFERENCES runs,
    step_seq        int NOT NULL,
    order_id        text NOT NULL REFERENCES orders,
    amount          bigint NOT NULL CHECK (amount > 0),
    status          text NOT NULL CHECK (status IN (
        'reserved', 'issued', 'released'
    )),
    payment_ref     text,
    PRIMARY KEY (run_id, step_seq)
);

CREATE TABLE IF NOT EXISTS appointments (
    run_id      uuid NOT NULL REFERENCES runs,
    step_seq    int NOT NULL,
    tenant_id   text NOT NULL REFERENCES tenants,
    slot        timestamptz NOT NULL,
    PRIMARY KEY (run_id, step_seq)
);
