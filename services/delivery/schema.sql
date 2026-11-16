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
    address TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shipment_owners (
    shipment_id INTEGER NOT NULL REFERENCES shipments(shipment_id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (shipment_id, user_id)
);