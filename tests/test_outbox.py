"""Producer side: transactional enqueue and deletion of a user's outbox rows."""
import uuid

import pytest

from cascade_common import inbox, lifecycle, outbox, schema
from conftest import wait_blocked_by
from sharing_helpers import SOURCE, count, place_order


def test_enqueue_one_row_per_destination_with_v1_event(producer):
    conn = producer.connect()
    eid = place_order(conn, [7, 3], v=5, destinations=["marketing", "delivery"])
    rows = conn.execute(
        "SELECT destination, event_type, owner_ids, payload, sent_at, attempts, last_error"
        " FROM outbox ORDER BY destination"
    ).fetchall()
    assert [r[0] for r in rows] == ["delivery", "marketing"]
    for _, etype, owner_ids, payload, sent_at, attempts, last_error in rows:
        assert (etype, owner_ids, sent_at, attempts, last_error) == ("order.created", [3, 7], None, 0, None)
        assert payload["event_id"] == str(eid)
        assert payload["type"] == "order.created" and payload["owners"] == [3, 7]
        assert payload["source"]["service"] == SOURCE["service"] and payload["data"] == {"v": 5}
        assert set(payload) == {"event_id", "type", "source", "owners", "data", "created_at"}


@pytest.mark.parametrize("outcome", ["rollback", "commit"])
def test_outbox_row_exists_iff_business_txn_commits(producer, outcome):
    conn = producer.connect()
    with conn.cursor() as cur:
        assert lifecycle.lock_for_write(cur, 1) is True
        cur.execute("INSERT INTO t_order (user_id) VALUES (1)")
        outbox.enqueue(cur, "consumer", "order.created", 1, SOURCE, {"v": 1})
    if outcome == "rollback":
        conn.rollback()
    else:
        conn.commit()
    n = 0 if outcome == "rollback" else 1
    assert count(conn, "SELECT count(*) FROM t_order") == n
    assert count(conn, "SELECT count(*) FROM outbox") == n


def test_enqueue_for_deleted_owner_raises_and_writes_nothing(producer):
    conn = producer.connect()
    with conn.cursor() as cur:
        lifecycle.mark_deleted(cur, 2)
    conn.commit()
    with conn.cursor() as cur, pytest.raises(outbox.OwnerDeleted):
        outbox.enqueue(cur, "consumer", "order.created", [1, 2], SOURCE, {"v": 1})
    conn.rollback()
    assert count(conn, "SELECT count(*) FROM outbox") == 0


def test_delete_for_user_removes_pending_sent_and_shared_rows_only(producer):
    conn = producer.connect()
    pending = place_order(conn, 1)
    sent = place_order(conn, 1)
    shared = place_order(conn, [1, 2])
    other = place_order(conn, 2)
    conn.execute("UPDATE outbox SET sent_at = now() WHERE event_id = %s", (sent,))
    conn.commit()
    assert count(conn, "SELECT count(*) FROM outbox") == 4

    with conn.cursor() as cur:
        lifecycle.mark_deleted(cur, 1)
        assert outbox.delete_for_user(cur, 1) == 3
    conn.commit()
    left = [r[0] for r in conn.execute("SELECT event_id FROM outbox").fetchall()]
    assert left == [other]
    assert {pending, sent, shared}.isdisjoint(left)


def test_delete_for_user_requires_tombstone(producer):
    conn = producer.connect()
    place_order(conn, 1)
    with conn.cursor() as cur, pytest.raises(RuntimeError, match="mark_deleted"):
        outbox.delete_for_user(cur, 1)
    conn.rollback()
    assert count(conn, "SELECT count(*) FROM outbox") == 1


def test_delete_for_user_sees_inflight_enqueue(producer, pool):
    """A writer's uncommitted enqueue holds the owner's share lock; deletion waits and then sees it."""
    uid = 9
    place_order(producer.connect(), uid)  # user exists
    w, d = producer.connect(), producer.connect()
    probe = producer.connect(autocommit=True)
    with w.cursor() as cur:
        assert lifecycle.lock_for_write(cur, uid) is True
        outbox.enqueue(cur, "consumer", "order.created", uid, SOURCE, {"v": 2})

    def deleter():
        with d.cursor() as cur:
            lifecycle.mark_deleted(cur, uid)
            n = outbox.delete_for_user(cur, uid)
        d.commit()
        return n

    fut = pool.submit(deleter)
    wait_blocked_by(probe, d.info.backend_pid, w.info.backend_pid)
    w.commit()
    assert fut.result(timeout=10) == 2  # the earlier row and the in-flight one
    assert count(probe, "SELECT count(*) FROM outbox") == 0
    with w.cursor() as cur, pytest.raises(outbox.OwnerDeleted):
        outbox.enqueue(cur, "consumer", "order.created", uid, SOURCE, {"v": 3})
    w.rollback()
    assert count(probe, "SELECT count(*) FROM outbox") == 0


def test_schema_applies_idempotently_alongside_lifecycle(make_db):
    d = make_db()
    conn = d.connect()
    schema.apply(conn, "lifecycle", "outbox", "inbox")
    conn.execute("CREATE TABLE t_order (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL)")
    conn.commit()
    eid = place_order(conn, 1)
    with conn.cursor() as cur:
        assert inbox.handle(cur, {"event_id": str(uuid.uuid4()), "owners": [1]}, lambda c, e: None) == "applied"
    conn.commit()
    schema.apply(conn, "lifecycle", "outbox", "inbox")
    schema.apply(conn, "inbox", "outbox")
    assert count(conn, "SELECT count(*) FROM outbox WHERE event_id = %s", eid) == 1
    assert count(conn, "SELECT count(*) FROM inbox") == 1
    assert lifecycle.get_status(conn.cursor(), 1) == "active"
    assert count(conn, "SELECT count(*) FROM pg_indexes WHERE tablename = 'outbox'") == 3
    conn.commit()
