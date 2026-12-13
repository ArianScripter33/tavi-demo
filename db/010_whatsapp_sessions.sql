-- 2-tier sovereign PostgreSQL 17 conversation & business memory (PII-redacted, shop_id isolated).

CREATE TABLE IF NOT EXISTS whatsapp_chat_turns (
    id BIGSERIAL PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    wa_id_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_whatsapp_chat_turns_lookup
    ON whatsapp_chat_turns (shop_id, wa_id_hash, id DESC);

CREATE TABLE IF NOT EXISTS shop_business_memory (
    shop_id TEXT PRIMARY KEY REFERENCES shops(id) ON DELETE CASCADE,
    business_profile TEXT NOT NULL DEFAULT '',
    operational_notes TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
