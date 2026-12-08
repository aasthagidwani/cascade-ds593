"""Producer/consumer helpers shared by the outbox, inbox and relay tests."""
from cascade_common import inbox, lifecycle, outbox

SOURCE = {"service": "test-producer", "table": "t_order", "id": 1}


def place_order(conn, owners, v=1, destinations="consumer"):
    """Producer business transaction: guard, business row, outbox row; commits. Returns event id."""
    ids = [owners] if isinstance(owners, int) else list(owners)
    try:
        with conn.cursor() as cur:
            assert lifecycle.lock_for_write(cur, ids) is True
            cur.execute("INSERT INTO t_order (user_id) VALUES (%s) RETURNING id", (ids[0],))
            oid = cur.fetchone()[0]
            eid = outbox.enqueue(cur, destinations, "order.created", ids,
                                 {**SOURCE, "id": oid}, {"v": v})
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return eid


def apply_copy(cur, event):
    for uid in event["owners"]:
        cur.execute(
            "INSERT INTO t_copy (event_id, user_id, v) VALUES (%s::uuid, %s, %s)",
            (event["event_id"], uid, event["data"]["v"]),
        )


def consume(conn, event, apply_fn=apply_copy):
    """Consumer endpoint body: handle in one transaction, commit (all results mean HTTP 200)."""
    try:
        with conn.cursor() as cur:
            result = inbox.handle(cur, event, apply_fn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return result


def delete_user(conn, uid):
    """Deleter: tombstone first, then delete the user's rows, one transaction."""
    with conn.cursor() as cur:
        lifecycle.mark_deleted(cur, uid)
        cur.execute("DELETE FROM t_copy WHERE user_id = %s", (uid,))
        n = cur.rowcount
    conn.commit()
    return n


def count(conn, sql, *args):
    return conn.execute(sql, args or None).fetchone()[0]


def event_of(conn, event_id, destination="consumer"):
    return conn.execute(
        "SELECT payload FROM outbox WHERE event_id = %s AND destination = %s", (event_id, destination)
    ).fetchone()[0]
