"""Consumer side: dedupe in the apply transaction, tombstone check, no deadlock with deletion.

Blocking is proven with pg_blocking_pids (wait_blocked_by), never by sleeping.
"""
import uuid

import pytest

from cascade_common import inbox, lifecycle
from conftest import wait_blocked_by
from sharing_helpers import apply_copy, consume, count, delete_user

COPIES = "SELECT count(*) FROM t_copy"
INBOX = "SELECT count(*) FROM inbox"


def ev(owners, v=1, event_id=None):
    return {
        "event_id": str(event_id or uuid.uuid4()),
        "type": "order.created",
        "source": {"service": "test-producer", "table": "t_order", "id": 1},
        "owners": [owners] if isinstance(owners, int) else list(owners),
        "data": {"v": v},
        "created_at": "2026-11-16T00:00:00+00:00",
    }


def test_duplicate_event_is_noop(consumer):
    conn = consumer.connect()
    e = ev(1)
    assert consume(conn, e) == inbox.APPLIED
    assert consume(conn, e) == inbox.DUPLICATE
    assert consume(conn, dict(e)) == inbox.DUPLICATE
    assert count(conn, COPIES) == 1 and count(conn, INBOX) == 1


@pytest.mark.parametrize("owners", [[5], [4, 5]], ids=["single-owner", "co-owner-deleted"])
def test_event_for_tombstoned_owner_dropped_nothing_written(consumer, owners):
    conn = consumer.connect()
    with conn.cursor() as cur:
        lifecycle.mark_deleted(cur, 5)
    conn.commit()
    assert consume(conn, ev(owners)) == inbox.DROPPED
    assert count(conn, COPIES) == 0 and count(conn, INBOX) == 0


def test_late_or_duplicate_event_after_deletion_does_not_resurrect(consumer):
    conn = consumer.connect()
    e = ev(6)
    assert consume(conn, e) == inbox.APPLIED
    assert delete_user(conn, 6) == 1
    assert consume(conn, e) == inbox.DROPPED          # duplicate redelivered after deletion
    assert consume(conn, ev(6, v=2)) == inbox.DROPPED  # new event that was delayed in transit
    assert count(conn, "SELECT count(*) FROM t_copy WHERE user_id = 6") == 0


def test_failed_apply_leaves_no_inbox_row_so_redelivery_applies(consumer):
    conn = consumer.connect()
    e = ev(1)

    def boom(cur, event):
        apply_copy(cur, event)
        raise RuntimeError("consumer crashed mid-apply")

    with pytest.raises(RuntimeError):
        consume(conn, e, boom)
    assert count(conn, COPIES) == 0 and count(conn, INBOX) == 0
    assert consume(conn, e) == inbox.APPLIED
    assert count(conn, COPIES) == 1


@pytest.mark.parametrize("first", ["commit", "rollback"])
def test_concurrent_duplicate_waits_for_first_delivery(consumer, pool, first):
    a, b = consumer.connect(), consumer.connect()
    probe = consumer.connect(autocommit=True)
    e = ev(1)
    with a.cursor() as cur:
        assert inbox.handle(cur, e, apply_copy) == inbox.APPLIED

    fut = pool.submit(consume, b, e)
    wait_blocked_by(probe, b.info.backend_pid, a.info.backend_pid)  # on the inbox primary key
    if first == "commit":
        a.commit()
        assert fut.result(timeout=10) == inbox.DUPLICATE
    else:
        a.rollback()
        assert fut.result(timeout=10) == inbox.APPLIED
    assert count(probe, COPIES) == 1 and count(probe, INBOX) == 1


def test_inflight_apply_then_deletion_sees_its_rows(consumer, pool):
    uid = 7
    consume(consumer.connect(), ev(uid))  # user known to the consumer
    c, d = consumer.connect(), consumer.connect()
    probe = consumer.connect(autocommit=True)
    with c.cursor() as cur:
        assert inbox.handle(cur, ev(uid, v=2), apply_copy) == inbox.APPLIED

    fut = pool.submit(delete_user, d, uid)
    wait_blocked_by(probe, d.info.backend_pid, c.info.backend_pid)
    c.commit()
    assert fut.result(timeout=10) == 2  # deletion's DELETE saw the in-flight apply
    assert count(probe, COPIES) == 0
    assert lifecycle.get_status(probe.cursor(), uid) == "deleted"


@pytest.mark.parametrize("known", [True, False], ids=["known-user", "unseen-user"])
def test_inflight_deletion_then_event_is_dropped(consumer, pool, known):
    uid = 8
    if known:
        consume(consumer.connect(), ev(uid))
    d, c = consumer.connect(), consumer.connect()
    probe = consumer.connect(autocommit=True)
    with d.cursor() as cur:
        assert lifecycle.mark_deleted(cur, uid) is True
        cur.execute("DELETE FROM t_copy WHERE user_id = %s", (uid,))

    e = ev(uid, v=2)
    fut = pool.submit(consume, c, e)
    wait_blocked_by(probe, c.info.backend_pid, d.info.backend_pid)
    d.commit()
    assert fut.result(timeout=10) == inbox.DROPPED
    assert count(probe, COPIES) == 0
    assert count(probe, "SELECT count(*) FROM inbox WHERE event_id = %s::uuid", e["event_id"]) == 0
