"""Relay: claim with FOR UPDATE SKIP LOCKED, at-least-once delivery, backoff, crash recovery.

Producer and consumer are separate databases. Blocking is shown with pg_blocking_pids, NOWAIT or
lock_timeout, never by sleeping. A crash is a real pg_terminate_backend of the relay's session.
"""
import json
import threading
from collections import Counter
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import pytest
from psycopg import errors

from cascade_common import lifecycle, outbox, relay
from conftest import wait_blocked_by
from sharing_helpers import consume, count, event_of, place_order

OUTBOX_ROW = "SELECT sent_at, attempts, last_error, next_attempt_at FROM outbox"


def ok(destination, event):
    return 200


def never(destination, event):
    raise AssertionError("nothing should have been due")


def test_backoff_is_exponential_and_bounded():
    assert [relay.backoff(n) for n in range(1, 9)] == [1, 2, 4, 8, 16, 32, 60, 60]
    assert relay.backoff(3, base=0.5, cap=1.5) == 1.5


def test_send_marks_sent_once(producer):
    p = producer.connect()
    eid = place_order(p, 1)
    sent = []
    r = producer.connect()
    assert relay.relay_once(r, lambda d, e: sent.append((d, e)) or 204) == (eid, "consumer", None)
    assert sent == [("consumer", event_of(p, eid))]
    sent_at, attempts, last_error, _ = p.execute(OUTBOX_ROW).fetchone()
    assert sent_at is not None and attempts == 1 and last_error is None
    assert relay.relay_once(r, never) is None


def test_relay_refuses_connection_with_open_transaction(producer):
    r = producer.connect()
    r.execute("SELECT 1")  # implicit BEGIN: a claim here would hold its lock until the caller commits
    with pytest.raises(RuntimeError, match="no open transaction"):
        relay.relay_once(r, ok)


def test_failed_send_backs_off_with_attempts_and_last_error(producer):
    place_order(producer.connect(), 1)
    r, probe = producer.connect(), producer.connect(autocommit=True)

    def clock():
        return probe.execute("SELECT clock_timestamp()").fetchone()[0]

    def unavailable(d, e):
        return 503

    def refused(d, e):
        raise ConnectionRefusedError("consumer down")

    for attempt, (send, err) in enumerate(
        [(unavailable, "HTTP 503"), (refused, "ConnectionRefusedError: consumer down")], start=1
    ):
        t0 = clock()
        assert relay.relay_once(r, send, base_delay=100, max_delay=150)[2] == err
        t1 = clock()
        sent_at, attempts, last_error, nxt = probe.execute(OUTBOX_ROW).fetchone()
        delay = timedelta(seconds=min(150, 100 * 2 ** (attempt - 1)))  # 100s, then capped at 150s
        assert (sent_at, attempts, last_error) == (None, attempt, err)
        assert t0 + delay <= nxt <= t1 + delay
        assert relay.relay_once(r, never) is None  # backing off: not due
        probe.execute("UPDATE outbox SET next_attempt_at = clock_timestamp()")  # skip the wait

    assert relay.relay_once(r, ok)[2] is None
    sent_at, attempts, last_error, _ = probe.execute(OUTBOX_ROW).fetchone()
    assert sent_at is not None and attempts == 3 and last_error is None


@pytest.mark.parametrize("crash", ["relay-killed-after-send", "ack-lost"])
def test_crash_between_send_and_mark_sent_redelivers_and_applies_once(producer, consumer, crash):
    eid = place_order(producer.connect(), 1, v=42)
    c = consumer.connect()
    probe = producer.connect(autocommit=True)
    r1 = producer.connect()
    results = []

    def deliver_then_crash(destination, event):
        results.append(consume(c, event))  # the consumer has committed
        if crash == "ack-lost":
            raise ConnectionResetError("response lost")
        # The relay process dies before it can mark the row sent (waits until the backend is gone).
        assert probe.execute("SELECT pg_terminate_backend(%s, 5000)", (r1.info.backend_pid,)).fetchone()[0]
        return 200

    if crash == "ack-lost":
        assert relay.relay_once(r1, deliver_then_crash)[2].startswith("ConnectionResetError")
        probe.execute("UPDATE outbox SET next_attempt_at = clock_timestamp()")  # skip the backoff wait
    else:
        with pytest.raises(psycopg.Error):
            relay.relay_once(r1, deliver_then_crash)
    assert probe.execute("SELECT sent_at FROM outbox").fetchone()[0] is None  # still due

    r2 = producer.connect()  # a restarted relay
    redeliver = lambda d, e: results.append(consume(c, e)) or 200  # noqa: E731
    assert relay.relay_once(r2, redeliver) == (eid, "consumer", None)
    assert results == ["applied", "duplicate"]
    assert c.execute("SELECT user_id, v FROM t_copy").fetchall() == [(1, 42)]
    assert probe.execute("SELECT sent_at IS NOT NULL FROM outbox").fetchone()[0] is True
    assert relay.relay_once(r2, never) is None


def test_two_relays_never_double_claim(producer, pool):
    p = producer.connect()
    events = {place_order(p, 1), place_order(p, 2)}
    a, b = producer.connect(), producer.connect()
    probe = producer.connect(autocommit=True)
    # Without SKIP LOCKED, b would wait for a's row lock: turn any wait into an error.
    b.execute("SET lock_timeout = '2s'")
    b.commit()
    in_send, release, claimed_by_a = threading.Event(), threading.Event(), []

    def slow(destination, event):
        claimed_by_a.append(event["event_id"])
        in_send.set()
        assert release.wait(10)
        return 200

    fut = pool.submit(relay.relay_once, a, slow)
    assert in_send.wait(10)
    with pytest.raises(errors.LockNotAvailable):  # a really holds its row while sending
        probe.execute("SELECT 1 FROM outbox WHERE event_id = %s::uuid FOR UPDATE NOWAIT", (claimed_by_a[0],))

    sent_by_b = []
    got = relay.relay_once(b, lambda d, e: sent_by_b.append(e["event_id"]) or 200)
    assert got is not None and str(got[0]) != claimed_by_a[0]
    assert relay.relay_once(b, never) is None  # a's row is skipped, not taken and not waited for
    release.set()
    assert str(fut.result(timeout=10)[0]) == claimed_by_a[0]
    assert sorted(claimed_by_a + sent_by_b) == sorted(str(e) for e in events)
    assert relay.relay_once(b, never) is None


def test_many_relays_send_every_row_exactly_once(producer, pool):
    p = producer.connect()
    for i in range(40):
        place_order(p, 1 + i % 5, destinations=["consumer", "marketing"])
    sends, barrier = [], threading.Barrier(4)

    def record(destination, event):
        sends.append((destination, event["event_id"]))
        return 200

    def worker(conn):
        barrier.wait(timeout=10)
        while relay.relay_once(conn, record) is not None:
            pass

    futs = [pool.submit(worker, producer.connect()) for _ in range(4)]
    for f in futs:
        f.result(timeout=60)
    assert len(sends) == 80 and set(Counter(sends).values()) == {1}
    assert count(p, "SELECT count(*) FROM outbox WHERE sent_at IS NULL OR attempts <> 1") == 0


def test_deletion_waits_for_inflight_send_then_removes_row(producer, pool):
    uid = 3
    place_order(producer.connect(), uid)
    r, d = producer.connect(), producer.connect()
    probe = producer.connect(autocommit=True)
    in_send, release = threading.Event(), threading.Event()

    def slow(destination, event):
        in_send.set()
        assert release.wait(10)
        return 200

    def deleter():
        with d.cursor() as cur:
            lifecycle.mark_deleted(cur, uid)
            n = outbox.delete_for_user(cur, uid)
        d.commit()
        return n

    fut_r = pool.submit(relay.relay_once, r, slow)
    assert in_send.wait(10)
    fut_d = pool.submit(deleter)
    wait_blocked_by(probe, d.info.backend_pid, r.info.backend_pid)
    release.set()
    assert fut_r.result(timeout=10)[2] is None
    assert fut_d.result(timeout=10) == 1  # re-checked the sent row version and still deleted it
    assert count(probe, "SELECT count(*) FROM outbox") == 0


# --- over real HTTP -----------------------------------------------------------------------

class _ConsumerHandler(BaseHTTPRequestHandler):
    """POST /events: inbox.handle in one transaction; 200 for applied, duplicate and dropped."""

    def do_POST(self):
        event = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        status, result = 200, None
        try:
            with psycopg.connect(dbname=self.server.dbname) as conn:
                result = consume(conn, event)
        except Exception as exc:  # noqa: BLE001 - surface as 500 so the relay retries
            status, result = 500, repr(exc)
        self.server.results.append(result)
        self.send_response(status if self.path == "/events" else 404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def endpoint(consumer):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ConsumerHandler)
    srv.dbname, srv.results = consumer.name, []
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def test_http_relay_loop_end_to_end(producer, consumer, endpoint, pool):
    c = consumer.connect()
    with c.cursor() as cur:
        lifecycle.mark_deleted(cur, 2)  # user 2 is already deleted at the consumer only
    c.commit()
    p = producer.connect()
    e1, _ = place_order(p, 1, v=10), place_order(p, 2, v=20)

    http = relay.http_sender({"consumer": f"http://127.0.0.1:{endpoint.server_port}/"})
    statuses, done, stop = [], threading.Event(), threading.Event()

    def send(destination, event):
        statuses.append(http(destination, event))
        if len(statuses) == 2:
            done.set()
        return statuses[-1]

    fut = pool.submit(relay.run, producer.connect(), send, stop, 0.05)
    assert done.wait(10)
    stop.set()
    fut.result(timeout=10)

    assert statuses == [200, 200]
    assert sorted(endpoint.results) == ["applied", "dropped"]
    assert count(p, "SELECT count(*) FROM outbox WHERE sent_at IS NOT NULL AND attempts = 1") == 2
    assert c.execute("SELECT user_id, v FROM t_copy").fetchall() == [(1, 10)]
    assert c.execute("SELECT event_id FROM inbox").fetchall() == [(e1,)]
    c.commit()

    # A duplicate POST (e.g. a relay that crashed before marking sent) is acknowledged and changes nothing.
    assert http("consumer", event_of(p, e1)) == 200
    assert endpoint.results[-1] == "duplicate"
    assert count(c, "SELECT count(*) FROM t_copy") == 1
