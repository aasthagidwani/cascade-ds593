# Lifecycle contract (for service write guards)

> **READ COMMITTED ONLY.** Every transaction that calls these functions must run at
> PostgreSQL's default isolation level, READ COMMITTED. Under REPEATABLE READ or SERIALIZABLE
> the deleter's snapshot is taken before it waits for the lock, so its DELETEs miss rows a
> writer committed in the meantime: data survives a "completed" deletion. The functions check
> the level and raise `RuntimeError` otherwise.

Code: `common/cascade_common/lifecycle.py`, schema `common/cascade_common/sql/lifecycle.sql`.
Each service database gets its own `user_lifecycle` table: `schema.apply(conn, "lifecycle")`
(idempotent, safe from several processes at once).

## API (cursor in; nothing commits; "deleted" is a return value, not an exception)
- `get_status(cur, user_id)` -> `"active" | "deleted" | None`. No lock. `None` = never seen.
  For display only; never use it to decide whether a write is allowed.
- `lock_for_write(cur, user_ids)` -> `bool`. One id or a list (all owners of the record).
  Creates missing rows as active, share-locks all of them in ascending id order until your
  transaction ends. True only if every owner is active.
- `mark_deleted(cur, user_id, operation_id=None)` -> `bool`. Creates the row if missing,
  locks it exclusively, sets it deleted. True if this call made the transition; False if it
  was already deleted (original `deleted_at` / `operation_id` are kept).

## Rules
1. **Writer**: call `lock_for_write` for every owner before touching that user's data, in the
   same transaction. On False, write nothing and roll back (or return the "user deleted" error).
2. **Deleter**: call `mark_deleted` before any DELETE, in the same transaction, then delete.
   Always call it, even when the service holds no rows for the user, so a late or retried
   message meets a tombstone instead of recreating the user.
3. Deleted is permanent. Rows are never removed, user ids are never reused. A trigger rejects
   DELETE, TRUNCATE, renumbering, and any UPDATE of a deleted row.
4. The table holds no personal data (id, status, timestamps, operation id); a deletion
   verifier can allowlist it (`eval/harness/verifier.py` allowlists the services' `user_state` instead).
5. READ COMMITTED only (see the box above). Use a non-autocommit connection and keep the
   transaction open through your writes: locks end with it, and autocommit releases them at once.

## What you get
- A writer that got True holds a share lock; `mark_deleted` waits for it to commit, and the
  deleter's following DELETE sees the writer's rows.
- A deleter that called `mark_deleted` holds an exclusive lock; writers wait, then get False.
- Writers of the same user do not block each other once the user's row exists. The very first
  write of a brand-new user briefly serializes concurrent first writers (they wait on the
  inserting transaction).
- Multi-owner writers never deadlock with each other, whatever order they pass ids in.

## Example
```python
with conn.transaction(), conn.cursor() as cur:          # writer
    if not lifecycle.lock_for_write(cur, [buyer_id, seller_id]):
        raise UserDeleted()                              # rolls back; nothing written
    cur.execute("INSERT INTO orders ...")

with conn.transaction(), conn.cursor() as cur:          # deleter
    lifecycle.mark_deleted(cur, user_id, operation_id)
    cur.execute("DELETE FROM orders WHERE user_id = %s", (user_id,))
```
Keep the lock short: do no network calls between `lock_for_write` and commit, or deletion of
that user waits for them (the deleter's lock is held until its commit, so writers wait out the
whole deletion). Do not call `mark_deleted` for a user you already share-locked: two such
transactions deadlock. Re-running `schema.apply` briefly locks the table. Needs PostgreSQL 14+.
Test resets must drop the database, not TRUNCATE `user_lifecycle`.
