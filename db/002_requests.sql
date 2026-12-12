CREATE TABLE IF NOT EXISTS issuance_attempts (
    id TEXT PRIMARY KEY,
    payment_request_id TEXT NOT NULL REFERENCES payment_requests(id),
    approval_id TEXT NOT NULL REFERENCES approvals(id),
    shop_id TEXT NOT NULL REFERENCES shops(id),
    order_id TEXT NOT NULL REFERENCES orders(id),
    order_revision INTEGER NOT NULL CHECK (order_revision >= 1),
    purpose TEXT NOT NULL DEFAULT 'deposit' CHECK (purpose IN ('deposit', 'balance')),
    bank_account_id TEXT NOT NULL,
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    currency TEXT NOT NULL DEFAULT 'MXN' CHECK (currency = 'MXN'),
    expiration_seconds INTEGER NOT NULL CHECK (expiration_seconds > 0),
    opaque_metadata_ref TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (
        status IN (
            'reserved',
            'issued',
            'outcome_unknown',
            'failed_pre_send',
            'resolved_cancelled'
        )
    ),
    provider_qr_id TEXT UNIQUE,
    provider_qr_string TEXT,
    last_error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_one_active_attempt_per_order_version
    ON issuance_attempts (shop_id, order_id, order_revision, purpose)
    WHERE status IN ('reserved', 'issued', 'outcome_unknown');

CREATE UNIQUE INDEX IF NOT EXISTS uq_attempt_per_approval
    ON issuance_attempts (approval_id);
