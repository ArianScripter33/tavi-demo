CREATE TABLE IF NOT EXISTS webhook_inbox (
    id BIGSERIAL PRIMARY KEY,
    environment TEXT NOT NULL,
    integration_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    filtered_payload_json JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'processed', 'conflict', 'rejected')
    ),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ,
    UNIQUE (environment, integration_id, delivery_id)
);

CREATE TABLE IF NOT EXISTS payment_receipts (
    id TEXT PRIMARY KEY,
    environment TEXT NOT NULL,
    integration_id TEXT NOT NULL,
    provider_transaction_id TEXT NOT NULL,
    provider_qr_id TEXT NOT NULL,
    bank_account_id TEXT NOT NULL,
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    currency TEXT NOT NULL,
    provider_status TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('webhook', 'provider_lookup')),
    outcome TEXT NOT NULL CHECK (outcome IN ('applied', 'in_review', 'rejected')),
    review_reason TEXT,
    order_id TEXT REFERENCES orders(id),
    payment_request_id TEXT REFERENCES payment_requests(id),
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (environment, integration_id, provider_transaction_id)
);

CREATE TABLE IF NOT EXISTS payment_applications (
    id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops(id),
    order_id TEXT NOT NULL REFERENCES orders(id),
    order_revision INTEGER NOT NULL CHECK (order_revision >= 1),
    receipt_id TEXT NOT NULL UNIQUE REFERENCES payment_receipts(id),
    payment_request_id TEXT NOT NULL REFERENCES payment_requests(id),
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (shop_id, order_id, order_revision)
);

CREATE TABLE IF NOT EXISTS release_effects (
    id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops(id),
    order_id TEXT NOT NULL REFERENCES orders(id),
    order_revision INTEGER NOT NULL CHECK (order_revision >= 1),
    effect_type TEXT NOT NULL DEFAULT 'ready_to_prepare',
    application_id TEXT NOT NULL UNIQUE REFERENCES payment_applications(id),
    idempotency_effect_key TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (shop_id, order_id, order_revision, effect_type)
);
