CREATE TABLE IF NOT EXISTS user_state (
    user_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deleted')),
    created_at TIMESTAMPTZ DEFAULT now(),
    tombstoned_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS shipments (
    shipment_id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    order_id INTEGER NOT NULL,
    address TEXT
);

CREATE TABLE IF NOT EXISTS shipment_owners (
    shipment_id INTEGER NOT NULL REFERENCES shipments(shipment_id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (shipment_id, user_id)
);

CREATE TABLE IF NOT EXISTS processed_messages (
    msg_id UUID PRIMARY KEY,
    received_at TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS lineage (
    local_table TEXT NOT NULL,
    local_id INTEGER NOT NULL,
    source_service TEXT NOT NULL,
    source_table TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    msg_id UUID NOT NULL,
    received_at TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS outbox (
    msg_id UUID PRIMARY KEY,
    dest_service TEXT NOT NULL,
    msg_type TEXT NOT NULL,
    owner_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'purged')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ DEFAULT now()
);