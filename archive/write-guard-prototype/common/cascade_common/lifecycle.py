"""Per-user lifecycle status: 'active' or 'deleted' (a permanent tombstone).

All functions take a cursor in the caller's transaction and never commit. They require
READ COMMITTED (see lifecycle-contract.md next to common/); any other isolation level raises RuntimeError.

Why it is safe (PostgreSQL row locks, Read Committed):
- A writer holds FOR SHARE on the user's row until it commits; mark_deleted needs FOR UPDATE,
  which conflicts, so the deleter waits for every in-flight writer to finish. Each later DELETE
  statement takes a fresh snapshot that includes those writers' committed rows.
- A deleter holds FOR UPDATE (then the row update) until it commits; a writer's FOR SHARE waits,
  then re-reads the latest row version and sees 'deleted'.
- A missing row is inserted first (ON CONFLICT DO NOTHING waits for a concurrent inserter to
  finish), so there is always a row to lock, including for a user deleted before first write.
- Ids are inserted and locked in ascending order, so multi-owner calls cannot deadlock each other.
"""

_INSERT = "INSERT INTO user_lifecycle (user_id) VALUES (%s) ON CONFLICT DO NOTHING"


def _ids(user_ids):
    ids = sorted({user_ids} if isinstance(user_ids, int) else set(user_ids))
    if not ids:
        raise ValueError("at least one user id is required")
    return ids


def _require_read_committed(isolation):
    if isolation != "read committed":
        raise RuntimeError(f"lifecycle requires READ COMMITTED, transaction is {isolation.upper()}")


def get_status(cur, user_id):
    """'active', 'deleted', or None if the user was never seen. Takes no lock."""
    cur.execute("SELECT status FROM user_lifecycle WHERE user_id = %s", (user_id,))
    row = cur.fetchone()
    return row[0] if row else None


def lock_for_write(cur, user_ids):
    """Share-lock the owners' rows (creating missing ones as active) until the transaction ends.

    Returns True only if every owner is active. On False the caller must write nothing.
    """
    ids = _ids(user_ids)
    for uid in ids:  # ascending: concurrent first writes of the same ids cannot deadlock
        cur.execute(_INSERT, (uid,))
    # ORDER BY is applied before the locking clause, so rows are locked in ascending order.
    cur.execute(
        "SELECT status, current_setting('transaction_isolation') FROM user_lifecycle"
        " WHERE user_id = ANY(%s) ORDER BY user_id FOR SHARE",
        (ids,),
    )
    rows = cur.fetchall()
    if len(rows) != len(ids):  # rows are never removed, so this would mean a broken schema
        raise RuntimeError("user_lifecycle row missing after insert")
    _require_read_committed(rows[0][1])
    return all(status == "active" for status, _ in rows)


def mark_deleted(cur, user_id, operation_id=None):
    """Tombstone the user. True if this call made the transition, False if already deleted.

    Waits for in-flight writers (their FOR SHARE locks) before returning. An existing tombstone
    keeps its original deleted_at and operation_id.
    """
    cur.execute(_INSERT, (user_id,))
    cur.execute(
        "SELECT status, current_setting('transaction_isolation') FROM user_lifecycle"
        " WHERE user_id = %s FOR UPDATE",
        (user_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise RuntimeError("user_lifecycle row missing after insert")
    status, isolation = row
    _require_read_committed(isolation)
    if status == "deleted":
        return False
    cur.execute(
        "UPDATE user_lifecycle SET status = 'deleted', deleted_at = clock_timestamp(),"
        " operation_id = %s WHERE user_id = %s",
        (operation_id, user_id),
    )
    return True
