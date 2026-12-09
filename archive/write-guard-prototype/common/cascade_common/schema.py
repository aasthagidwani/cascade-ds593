"""Apply bundled SQL files idempotently and safely from concurrent processes."""
from pathlib import Path

SQL_DIR = Path(__file__).with_name("sql")

# One key for all schema work: DDL like CREATE TABLE IF NOT EXISTS is not safe when two
# sessions run it at once (both can pass the existence check), so apply() serializes.
LOCK_KEY = 0x0CA5CADE


def apply(conn, *modules):
    """Run sql/<module>.sql for each module, in order, under pg_advisory_xact_lock.

    Commits on success if no transaction was open; inside an open transaction it uses a
    savepoint and the lock is held until the caller's transaction ends.
    """
    if not modules:
        raise ValueError("apply() needs at least one module name")
    scripts = [(SQL_DIR / f"{m}.sql").read_text(encoding="utf-8") for m in modules]
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
            for sql in scripts:
                cur.execute(sql)
