"""Races between writers and deleters, each on its own connection and thread.

Blocking is proven by observing the lock graph (pg_blocking_pids) or by lock_timeout / NOWAIT,
never by sleeping. t_data(user_id, v) stands in for a service's per-user data.
"""
import threading

import pytest
from psycopg import errors

from cascade_common import lifecycle, schema
from conftest import wait_blocked_by


def status(conn, uid):
    with conn.cursor() as cur:
        return lifecycle.get_status(cur, uid)


def data_rows(conn, uid):
    return conn.execute("SELECT count(*) FROM t_data WHERE user_id = %s", (uid,)).fetchone()[0]


def precreate(db, uid):
    conn = db.connect()
    with conn.cursor() as cur:
        assert lifecycle.lock_for_write(cur, uid) is True
    conn.commit()
    conn.close()


def write(conn, uids, v=1):
    """The writer side of the contract: lock, write only if allowed, commit or roll back."""
    ids = [uids] if isinstance(uids, int) else list(uids)
    with conn.cursor() as cur:
        ok = lifecycle.lock_for_write(cur, ids)
        if ok:
            for uid in ids:
                cur.execute("INSERT INTO t_data (user_id, v) VALUES (%s, %s)", (uid, v))
    if ok:
        conn.commit()
    else:
        conn.rollback()
    return ok


def delete(conn, uid):
    """The deleter side of the contract: tombstone first, then delete, one transaction."""
    with conn.cursor() as cur:
        made = lifecycle.mark_deleted(cur, uid)
        cur.execute("DELETE FROM t_data WHERE user_id = %s", (uid,))
        n = cur.rowcount
    conn.commit()
    return made, n


@pytest.mark.parametrize("preexisting", [True, False], ids=["known-user", "first-write"])
def test_writer_then_deleter(db, probe, pool, preexisting):
    uid = 42
    if preexisting:
        precreate(db, uid)
    w, d = db.connect(), db.connect()
    with w.cursor() as cur:
        assert lifecycle.lock_for_write(cur, uid) is True
        cur.execute("INSERT INTO t_data (user_id, v) VALUES (%s, 1)", (uid,))

    fut = pool.submit(delete, d, uid)
    wait_blocked_by(probe, d.info.backend_pid, w.info.backend_pid)
    assert not fut.done()
    w.commit()

    # The deleter's DELETE runs after the writer committed and must see (and remove) its row.
    assert fut.result(timeout=10) == (True, 1)
    assert status(probe, uid) == "deleted"
    assert data_rows(probe, uid) == 0


@pytest.mark.parametrize("preexisting", [True, False], ids=["known-user", "unseen-user"])
def test_deleter_then_writer(db, probe, pool, preexisting):
    uid = 43
    if preexisting:
        precreate(db, uid)
    d, w = db.connect(), db.connect()
    with d.cursor() as cur:
        assert lifecycle.mark_deleted(cur, uid) is True

    fut = pool.submit(write, w, uid)
    wait_blocked_by(probe, w.info.backend_pid, d.info.backend_pid)
    assert not fut.done()
    d.commit()

    assert fut.result(timeout=10) is False
    assert status(probe, uid) == "deleted"
    assert data_rows(probe, uid) == 0


def test_two_writers_on_one_user_do_not_block(db, probe):
    uid = 44
    precreate(db, uid)
    a, b = db.connect(), db.connect()
    with a.cursor() as cur:
        assert lifecycle.lock_for_write(cur, uid) is True
        cur.execute("INSERT INTO t_data (user_id, v) VALUES (%s, 1)", (uid,))
    # A really holds a row lock: a FOR UPDATE request fails immediately.
    with pytest.raises(errors.LockNotAvailable):
        probe.execute("SELECT 1 FROM user_lifecycle WHERE user_id = %s FOR UPDATE NOWAIT", (uid,))

    # B would wait forever if it conflicted with A (A commits only afterwards); lock_timeout turns
    # any wait into an error instead.
    b.execute("SET LOCAL lock_timeout = '2s'")
    with b.cursor() as cur:
        assert lifecycle.lock_for_write(cur, uid) is True
        cur.execute("INSERT INTO t_data (user_id, v) VALUES (%s, 2)", (uid,))
    b.commit()
    a.commit()
    assert data_rows(probe, uid) == 2


def test_multi_owner_inserts_missing_rows_in_ascending_order(db, probe, pool):
    # H holds an uncommitted first write for user 2. W asks for [2, 1]. Ascending order means W
    # inserts 1 and then waits on 2, so a third session inserting 1 must wait on W.
    h, w, p = db.connect(), db.connect(), db.connect()
    with h.cursor() as cur:
        assert lifecycle.lock_for_write(cur, 2) is True

    fut = pool.submit(write, w, [2, 1])
    wait_blocked_by(probe, w.info.backend_pid, h.info.backend_pid)
    p.execute("SET LOCAL lock_timeout = '200ms'")
    with pytest.raises(errors.LockNotAvailable):
        p.execute("INSERT INTO user_lifecycle (user_id) VALUES (1) ON CONFLICT DO NOTHING")
    p.rollback()

    h.commit()
    assert fut.result(timeout=10) is True
    assert data_rows(probe, 1) == 1 and data_rows(probe, 2) == 1


def test_multi_owner_opposite_order_never_deadlocks(db, pool):
    a, b = db.connect(), db.connect()
    barrier = threading.Barrier(2)

    def go(conn, ids):
        barrier.wait(timeout=10)
        return write(conn, ids)

    for r in range(100):
        x, y = 1000 + 2 * r, 1001 + 2 * r  # fresh users: both sessions race on the inserts
        fa = pool.submit(go, a, [x, y])
        fb = pool.submit(go, b, [y, x])
        # A deadlock would surface here as errors.DeadlockDetected.
        assert fa.result(timeout=30) is True
        assert fb.result(timeout=30) is True


@pytest.mark.parametrize("preexisting", [False, True], ids=["first-write", "known-user"])
def test_race_write_vs_delete(db, probe, pool, preexisting):
    # first-write: the spec's case (both sessions race to create the row). known-user: the row
    # already exists, so only the row locks order the two sessions.
    w, d = db.connect(), db.connect()
    barrier = threading.Barrier(2)
    outcomes = {True: 0, False: 0}

    def writer(uid):
        barrier.wait(timeout=10)
        return write(w, uid)

    def deleter(uid):
        barrier.wait(timeout=10)
        return delete(d, uid)

    for r in range(200):
        uid = 5000 + r
        if preexisting:
            precreate(db, uid)
        fw, fd = pool.submit(writer, uid), pool.submit(deleter, uid)
        wrote = fw.result(timeout=30)
        made, _ = fd.result(timeout=30)
        assert made is True
        outcomes[wrote] += 1
        # Invariant: deleted implies no data for that user.
        assert status(probe, uid) == "deleted"
        assert data_rows(probe, uid) == 0, f"round {r}: data survived deletion"
    print("writer outcomes over 200 rounds:", outcomes)
    # Both orders must actually have occurred, or the invariant was only checked one way.
    assert outcomes[True] > 0 and outcomes[False] > 0, outcomes


# --- schema.apply under concurrency --------------------------------------------------------

def test_schema_apply_from_two_threads(empty_db, pool):
    a, b = empty_db.connect(), empty_db.connect()
    barrier = threading.Barrier(2)

    def go(conn):
        barrier.wait(timeout=10)
        schema.apply(conn, "lifecycle")

    fa, fb = pool.submit(go, a), pool.submit(go, b)
    fa.result(timeout=30)
    fb.result(timeout=30)
    with a.cursor() as cur:
        assert lifecycle.mark_deleted(cur, 1) is True
    a.commit()


def test_schema_apply_waits_for_advisory_lock(empty_db, pool):
    holder, applier = empty_db.connect(), empty_db.connect()
    observer = empty_db.connect(autocommit=True)
    holder.execute("SELECT pg_advisory_xact_lock(%s)", (schema.LOCK_KEY,))

    fut = pool.submit(schema.apply, applier, "lifecycle")
    wait_blocked_by(observer, applier.info.backend_pid, holder.info.backend_pid)
    assert observer.execute("SELECT to_regclass('user_lifecycle')").fetchone()[0] is None
    holder.commit()

    fut.result(timeout=10)
    assert observer.execute("SELECT to_regclass('user_lifecycle')").fetchone()[0] is not None
