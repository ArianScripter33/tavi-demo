-- Durable PostgreSQL inbox for asynchronous WhatsApp webhook processing (expand-only).
-- Raw phone numbers (from_wa_id) are NEVER stored in plaintext; the transient message envelope
-- is authenticated-encrypted (AES-256-GCM) and scrubbed to NULL once the row reaches a terminal
-- state ('processed' or 'failed').

CREATE TABLE IF NOT EXISTS whatsapp_webhook_inbox (
    id BIGSERIAL PRIMARY KEY,
    wamid TEXT NOT NULL UNIQUE REFERENCES whatsapp_inbound_messages(wamid) ON DELETE CASCADE,
    phone_number_id TEXT NOT NULL,
    sender_hash TEXT NOT NULL,
    message_type TEXT NOT NULL,
    encrypted_payload BYTEA,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'processing', 'processed', 'failed')
    ),
    attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TIMESTAMPTZ,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_error TEXT,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ,
    CONSTRAINT whatsapp_webhook_inbox_scrubbed_terminal CHECK (
        status NOT IN ('processed', 'failed') OR encrypted_payload IS NULL
    )
);

CREATE INDEX IF NOT EXISTS idx_whatsapp_webhook_inbox_due
    ON whatsapp_webhook_inbox (phone_number_id, status, next_attempt_at, id)
    WHERE status IN ('pending', 'processing');

CREATE INDEX IF NOT EXISTS idx_whatsapp_webhook_inbox_sender_active
    ON whatsapp_webhook_inbox (phone_number_id, sender_hash, status)
    WHERE status IN ('pending', 'processing');
