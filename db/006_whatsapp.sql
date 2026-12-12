-- WhatsApp Business Cloud API channel adapter (expand-only)
-- Stores only SHA-256 hashes of normalized WhatsApp IDs; raw phone numbers are never persisted.

CREATE TABLE IF NOT EXISTS whatsapp_channel_links (
    id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops(id),
    person_id TEXT NOT NULL REFERENCES persons(id),
    wa_id_hash TEXT NOT NULL UNIQUE,
    client_grant_id TEXT NOT NULL REFERENCES client_grants(id),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (shop_id, person_id) REFERENCES memberships(shop_id, person_id)
);

CREATE INDEX IF NOT EXISTS idx_whatsapp_links_shop_person
    ON whatsapp_channel_links (shop_id, person_id);

CREATE TABLE IF NOT EXISTS whatsapp_inbound_messages (
    wamid TEXT PRIMARY KEY,
    phone_number_id TEXT NOT NULL,
    sender_hash TEXT NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
