CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_state (
    user_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deleted')),
    created_at TIMESTAMPTZ DEFAULT now(),
    tombstoned_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS orders (
    order_id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    product TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_owners (
    order_id INTEGER NOT NULL REFERENCES orders(order_id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (order_id, user_id)
);

