CREATE TABLE IF NOT EXISTS user_state (
    user_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deleted')),
    created_at TIMESTAMPTZ DEFAULT now(),
    tombstoned_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS purchases (
    purchase_id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    order_id INTEGER NOT NULL,
    product TEXT NOT NULL,
    source TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS purchase_owners (
    purchase_id INTEGER NOT NULL REFERENCES purchases(purchase_id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (purchase_id, user_id)
);

CREATE TABLE IF NOT EXISTS profiles (
    user_id INTEGER PRIMARY KEY,
    purchase_count INTEGER NOT NULL DEFAULT 0,
    last_product TEXT,
    updated_at TIMESTAMPTZ DEFAULT now()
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

CREATE TABLE IF NOT EXISTS delivery_events (
    event_id INTEGER PRIMARY KEY,
    shipment_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    order_id INTEGER NOT NULL,
    address TEXT,
    source TEXT NOT NULL DEFAULT 'delivery',
    received_at TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS delivery_event_owners (
    event_id INTEGER NOT NULL REFERENCES delivery_events(event_id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (event_id, user_id)
);
