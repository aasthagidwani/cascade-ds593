-- Transactional outbox: one row per (event, destination), written in the producer's business
-- transaction. Payloads are personal data, so outbox.delete_for_user removes every row that names
-- the user, sent or not. Safe to apply repeatedly (schema.apply serializes appliers).
CREATE TABLE IF NOT EXISTS outbox (
    event_id        UUID NOT NULL,
    destination     TEXT NOT NULL,
    event_type      TEXT NOT NULL,
    owner_ids       INTEGER[] NOT NULL
                    CHECK (cardinality(owner_ids) > 0 AND array_position(owner_ids, NULL) IS NULL),
    payload         JSONB NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    sent_at         TIMESTAMPTZ,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (event_id, destination)
);

CREATE INDEX IF NOT EXISTS outbox_due ON outbox (next_attempt_at) WHERE sent_at IS NULL;
CREATE INDEX IF NOT EXISTS outbox_owner_ids ON outbox USING GIN (owner_ids);
