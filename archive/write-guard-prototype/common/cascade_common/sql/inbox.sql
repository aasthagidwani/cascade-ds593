-- Idempotent consumer: an event id is recorded in the same transaction that applies the event,
-- so a redelivered event finds its id and is skipped. Holds no personal data. Safe to re-apply.
CREATE TABLE IF NOT EXISTS inbox (
    event_id    UUID PRIMARY KEY,
    received_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
