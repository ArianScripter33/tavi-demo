-- S-06 Audit hardening migration (expand-only)

-- 1. Support atomic reserved -> in_flight transition to prevent duplicate POST /codi/qr.
ALTER TABLE issuance_attempts DROP CONSTRAINT IF EXISTS issuance_attempts_status_check;
ALTER TABLE issuance_attempts
    ADD CONSTRAINT issuance_attempts_status_check CHECK (
        status IN (
            'reserved',
            'in_flight',
            'issued',
            'outcome_unknown',
            'failed_pre_send',
            'resolved_cancelled'
        )
    );

DROP INDEX IF EXISTS uq_one_active_attempt_per_order_version;
CREATE UNIQUE INDEX uq_one_active_attempt_per_order_version
    ON issuance_attempts (shop_id, order_id, order_revision, purpose)
    WHERE status IN ('reserved', 'in_flight', 'issued', 'outcome_unknown');

-- 2. Support lease-based inbox claiming so HTTP I/O never runs inside open DB transactions.
ALTER TABLE webhook_inbox ADD COLUMN IF NOT EXISTS locked_until TIMESTAMPTZ;
ALTER TABLE webhook_inbox DROP CONSTRAINT IF EXISTS webhook_inbox_status_check;
ALTER TABLE webhook_inbox
    ADD CONSTRAINT webhook_inbox_status_check CHECK (
        status IN ('pending', 'processing', 'processed', 'conflict', 'rejected')
    );

-- 3. Allow 0-cent failed/anomalous receipts in review without fabricating 1 cent.
ALTER TABLE payment_receipts DROP CONSTRAINT IF EXISTS payment_receipts_amount_cents_check;
ALTER TABLE payment_receipts
    ADD CONSTRAINT payment_receipts_amount_cents_check CHECK (amount_cents >= 0);
