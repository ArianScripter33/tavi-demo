ALTER TABLE webhook_inbox
    ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE INDEX IF NOT EXISTS idx_webhook_inbox_unsettled
    ON webhook_inbox (environment, integration_id, id)
    WHERE status IN ('pending', 'processing');
