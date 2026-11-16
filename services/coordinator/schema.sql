CREATE TABLE IF NOT EXISTS deletion_tasks (
    operation_id UUID PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS deletion_targets (
    operation_id UUID NOT NULL
        REFERENCES deletion_tasks(operation_id),
    service_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'completed', 'partial')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_error TEXT,
    completed_at TIMESTAMPTZ,
    PRIMARY KEY (operation_id, service_name)
);