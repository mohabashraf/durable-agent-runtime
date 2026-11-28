-- Demo data for Postman and manual exploration (FR11). Idempotent.
-- Limit $100: order 1001 ($80) refunds directly, 2002 ($500) and 2003
-- ($300) need a human. Tenant 'other' exists to demo isolation.

INSERT INTO tenants (id, refund_approval_limit, allowed_tools) VALUES
    ('demo', 10000, ARRAY['lookup_order', 'issue_refund', 'book_appointment']),
    ('other', 10000, ARRAY['lookup_order', 'issue_refund'])
ON CONFLICT (id) DO NOTHING;

INSERT INTO orders (id, tenant_id, customer, total) VALUES
    ('1001', 'demo', 'Ana', 8000),
    ('1002', 'demo', 'Bea', 4500),
    ('2002', 'demo', 'Ben', 50000),
    ('2003', 'demo', 'Cy', 30000),
    ('9001', 'other', 'Dee', 6000)
ON CONFLICT (id) DO NOTHING;
