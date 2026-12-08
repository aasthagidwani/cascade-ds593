-- Per-user lifecycle status. Holds no personal data. Safe to apply repeatedly; schema.apply
-- serializes concurrent appliers with an advisory lock.
CREATE TABLE IF NOT EXISTS user_lifecycle (
    user_id      INTEGER PRIMARY KEY,
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','deleted')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    deleted_at   TIMESTAMPTZ,
    operation_id UUID,
    CHECK ((status = 'deleted') = (deleted_at IS NOT NULL))
);

-- Tombstones are permanent and ids are never reused: no row removal, no renumbering,
-- and a deleted row is immutable (so no reactivation and no rewritten deleted_at/operation_id).
CREATE OR REPLACE FUNCTION user_lifecycle_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'user_lifecycle: rows are never deleted (user_id %)', OLD.user_id;
    ELSIF TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION 'user_lifecycle: table is never truncated';
    ELSIF NEW.user_id <> OLD.user_id THEN
        RAISE EXCEPTION 'user_lifecycle: user_id is immutable (user_id %)', OLD.user_id;
    ELSIF OLD.status = 'deleted' THEN
        RAISE EXCEPTION 'user_lifecycle: user % is deleted; tombstones are immutable', OLD.user_id;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER user_lifecycle_guard
    BEFORE UPDATE OR DELETE ON user_lifecycle
    FOR EACH ROW EXECUTE FUNCTION user_lifecycle_guard();

CREATE OR REPLACE TRIGGER user_lifecycle_no_truncate
    BEFORE TRUNCATE ON user_lifecycle
    FOR EACH STATEMENT EXECUTE FUNCTION user_lifecycle_guard();
