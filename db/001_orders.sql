CREATE TABLE IF NOT EXISTS shops (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    active_bank_account_id TEXT,
    bank_account_active BOOLEAN NOT NULL DEFAULT FALSE,
    masked_destination TEXT NOT NULL DEFAULT '****',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS persons (
    id TEXT PRIMARY KEY,
    external_issuer TEXT NOT NULL,
    external_sub TEXT NOT NULL,
    display_name TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (external_issuer, external_sub)
);

CREATE TABLE IF NOT EXISTS memberships (
    id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops(id),
    person_id TEXT NOT NULL REFERENCES persons(id),
    role TEXT NOT NULL CHECK (role IN ('owner', 'kitchen')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (shop_id, person_id)
);

CREATE TABLE IF NOT EXISTS client_grants (
    id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops(id),
    person_id TEXT NOT NULL REFERENCES persons(id),
    client_name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    scopes TEXT[] NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (shop_id, person_id) REFERENCES memberships(shop_id, person_id)
);

CREATE TABLE IF NOT EXISTS web_sessions (
    id TEXT PRIMARY KEY,
    person_id TEXT NOT NULL REFERENCES persons(id),
    shop_id TEXT NOT NULL REFERENCES shops(id),
    session_token_hash TEXT NOT NULL UNIQUE,
    csrf_token TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pending_login_drafts (
    opaque_ref TEXT PRIMARY KEY,
    person_id TEXT,
    shop_id TEXT,
    order_id TEXT,
    payload_json JSONB NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS invitations (
    id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops(id),
    inviter_person_id TEXT NOT NULL REFERENCES persons(id),
    intended_person_id TEXT NOT NULL REFERENCES persons(id),
    role TEXT NOT NULL CHECK (role IN ('owner', 'kitchen')),
    secret_hash TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'redeemed', 'revoked', 'expired')),
    expires_at TIMESTAMPTZ NOT NULL,
    redeemed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops(id),
    reference TEXT NOT NULL,
    customer_alias TEXT NOT NULL DEFAULT '',
    product TEXT NOT NULL,
    delivery_date TEXT,
    total_cents BIGINT NOT NULL CHECK (total_cents > 0),
    deposit_cents BIGINT NOT NULL CHECK (deposit_cents > 0 AND deposit_cents <= total_cents),
    deposit_applied_cents BIGINT NOT NULL DEFAULT 0 CHECK (deposit_applied_cents >= 0),
    ready_to_prepare BOOLEAN NOT NULL DEFAULT FALSE,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (shop_id, reference)
);

CREATE TABLE IF NOT EXISTS order_assignments (
    shop_id TEXT NOT NULL,
    order_id TEXT NOT NULL REFERENCES orders(id),
    person_id TEXT NOT NULL REFERENCES persons(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (shop_id, order_id, person_id)
);

CREATE TABLE IF NOT EXISTS idempotency_records (
    shop_id TEXT NOT NULL REFERENCES shops(id),
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    response_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (shop_id, operation, idempotency_key)
);

CREATE TABLE IF NOT EXISTS payment_requests (
    id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops(id),
    order_id TEXT NOT NULL REFERENCES orders(id),
    order_revision INTEGER NOT NULL CHECK (order_revision >= 1),
    purpose TEXT NOT NULL DEFAULT 'deposit' CHECK (purpose IN ('deposit', 'balance')),
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    currency TEXT NOT NULL DEFAULT 'MXN' CHECK (currency = 'MXN'),
    bank_account_id TEXT NOT NULL,
    masked_destination TEXT NOT NULL,
    expiration_seconds INTEGER NOT NULL CHECK (expiration_seconds > 0),
    state TEXT NOT NULL CHECK (
        state IN (
            'draft',
            'awaiting_confirmation',
            'outcome_unknown',
            'requested',
            'awaiting_payment',
            'expired',
            'payment_observed',
            'reconciled',
            'fulfilled',
            'cancelled',
            'exception'
        )
    ),
    created_by_person_id TEXT NOT NULL REFERENCES persons(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_active_payment_request_per_version
    ON payment_requests (shop_id, order_id, order_revision, purpose)
    WHERE state NOT IN ('cancelled', 'expired');

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    payment_request_id TEXT NOT NULL REFERENCES payment_requests(id),
    shop_id TEXT NOT NULL REFERENCES shops(id),
    order_id TEXT NOT NULL REFERENCES orders(id),
    order_revision INTEGER NOT NULL,
    bank_account_id TEXT NOT NULL,
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    currency TEXT NOT NULL DEFAULT 'MXN' CHECK (currency = 'MXN'),
    expiration_seconds INTEGER NOT NULL CHECK (expiration_seconds > 0),
    approved_by_person_id TEXT NOT NULL REFERENCES persons(id),
    status TEXT NOT NULL DEFAULT 'valid' CHECK (status IN ('valid', 'consumed', 'invalidated')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    consumed_at TIMESTAMPTZ,
    invalidated_at TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_valid_approval_per_request
    ON approvals (payment_request_id)
    WHERE status = 'valid';

CREATE TABLE IF NOT EXISTS audit_log (
    id BIGSERIAL PRIMARY KEY,
    shop_id TEXT NOT NULL,
    actor_person_id TEXT,
    actor_client_id TEXT,
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
