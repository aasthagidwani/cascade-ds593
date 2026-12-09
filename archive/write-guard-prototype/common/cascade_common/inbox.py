"""Idempotent, lifecycle-checked consumer (inbox side). Cursor in, never commits; READ COMMITTED only.

handle() runs in one consumer transaction: share-lock the owners' lifecycle rows, record the event
id, apply. The caller commits, then answers 200 for every result ("applied", "duplicate",
"dropped") so the relay stops retrying; on an exception it rolls back and answers 5xx.

- Dedupe: the inbox row commits or rolls back together with apply_fn's writes, so a redelivery after
  a lost ack finds the id and is skipped, and a failed apply leaves no id behind. Two concurrent
  deliveries of one event serialize on the inbox primary key: the second waits for the first, then
  sees a conflict (first committed) or inserts and applies (first rolled back).
- No resurrection: a deleted owner makes the event a no-op, whether it is late, duplicate or new.
  The lock is held to commit, so a concurrent mark_deleted waits and its DELETEs see what we wrote
  (lifecycle contract). apply_fn must not call mark_deleted (deadlock, see the contract).
"""
import uuid

from cascade_common import lifecycle

APPLIED, DUPLICATE, DROPPED = "applied", "duplicate", "dropped"


def handle(cur, event, apply_fn):
    """Apply a v1 event at most once. apply_fn(cur, event) writes the consumer's rows.

    Returns DROPPED if any owner is deleted (nothing applied, no inbox row), DUPLICATE if the event
    id was already recorded, else APPLIED.
    """
    event_id = uuid.UUID(str(event["event_id"]))
    owners = [int(o) for o in event["owners"]]
    # Lifecycle first: a tombstone wins over everything, including the dedupe record.
    if not lifecycle.lock_for_write(cur, owners):
        return DROPPED
    cur.execute("INSERT INTO inbox (event_id) VALUES (%s) ON CONFLICT DO NOTHING", (event_id,))
    if cur.rowcount == 0:
        return DUPLICATE
    apply_fn(cur, event)
    return APPLIED
