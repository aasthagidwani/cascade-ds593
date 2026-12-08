"""Transactional outbox (producer side). Cursor in, never commits; READ COMMITTED only.

enqueue() writes the event in the caller's business transaction, so the event exists exactly when
the business row does: a rolled-back transaction leaves neither. delete_for_user() runs in the
deletion transaction after lifecycle.mark_deleted() and removes every row naming the user.

Why delete_for_user cannot miss a row (Read Committed):
- enqueue() share-locks the owners' lifecycle rows (lifecycle.lock_for_write). mark_deleted waits
  for that lock, so an in-flight enqueue commits first and the DELETE's fresh snapshot sees it.
- After the tombstone commits, enqueue() for that user fails (OwnerDeleted), so no row can appear.
- A row a relay is sending is row-locked; the DELETE waits for the relay's commit and then
  re-checks the new row version (owner_ids never change), so it is still removed.
"""
import uuid
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from cascade_common import lifecycle


class OwnerDeleted(Exception):
    """enqueue() was called for a deleted owner: the caller skipped its write guard."""


def enqueue(cur, destinations, event_type, owners, source, data, event_id=None):
    """Add one outbox row per destination for a v1 event; returns the event id (uuid.UUID).

    owners: user id or ids the event is about. source: {"service", "table", "id"}. data: JSON-able.
    Raises OwnerDeleted (write nothing, roll back) if any owner is deleted.
    """
    dests = [destinations] if isinstance(destinations, str) else list(destinations)
    if not dests:
        raise ValueError("at least one destination is required")
    owner_ids = sorted({owners} if isinstance(owners, int) else set(owners))
    # Normally a no-op re-lock inside the caller's guarded transaction; it is what makes a
    # missing guard fail closed instead of leaving a deleted user's data in the outbox.
    if not lifecycle.lock_for_write(cur, owner_ids):
        raise OwnerDeleted(owner_ids)
    eid = uuid.UUID(str(event_id)) if event_id is not None else uuid.uuid4()
    payload = {
        "event_id": str(eid),
        "type": event_type,
        "source": source,
        "owners": owner_ids,
        "data": data,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    for dest in dests:
        cur.execute(
            "INSERT INTO outbox (event_id, destination, event_type, owner_ids, payload)"
            " VALUES (%s, %s, %s, %s::int[], %s)",
            (eid, dest, event_type, owner_ids, Jsonb(payload)),
        )
    return eid


def delete_for_user(cur, user_id):
    """Delete every outbox row (pending or sent) whose owners include user_id; returns the count.

    Call after lifecycle.mark_deleted(cur, user_id) in the same transaction; raises RuntimeError if
    the user is not tombstoned. May wait for a relay that is sending one of the rows (bounded by
    the relay's send timeout).
    """
    if lifecycle.get_status(cur, user_id) != "deleted":
        raise RuntimeError("outbox.delete_for_user: call lifecycle.mark_deleted first, same transaction")
    cur.execute("DELETE FROM outbox WHERE owner_ids @> ARRAY[%s]::int[]", (user_id,))
    return cur.rowcount
