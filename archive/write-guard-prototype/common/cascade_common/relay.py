"""Outbox relay: at-least-once delivery of outbox rows to {destination}/events.

The relay owns its connection and transactions (unlike the cursor-in modules). Each relay_once()
is one transaction: claim one due row FOR UPDATE SKIP LOCKED, send it, record the outcome, commit.

- No double claim: the row lock is held through the send. Another relay skips locked rows; once the
  claimer commits, a relay that already read the row re-checks it under Read Committed and finds
  sent_at set. A crashed relay's lock dies with its connection, so the row is simply due again.
- At-least-once: sent_at is set only after a 2xx. A crash after the consumer's commit but before
  ours re-sends the event; the consumer's inbox makes that a no-op.
- The relay holds no lifecycle locks and its transaction is not a business transaction. While it
  sends, outbox.delete_for_user on that row waits for it (bounded by the sender's timeout).
- Failures: attempts += 1, last_error, next_attempt_at = now + backoff(attempts). Never gives up.
- Rows are sent in next_attempt_at order with no per-user ordering; consumers must not rely on order.
"""
import json
import urllib.error
import urllib.request

from psycopg import pq

_CLAIM = (
    "SELECT event_id, destination, payload, attempts FROM outbox"
    " WHERE sent_at IS NULL AND next_attempt_at <= clock_timestamp()"
    " ORDER BY next_attempt_at LIMIT 1 FOR UPDATE SKIP LOCKED"
)


def backoff(attempts, base=1.0, cap=60.0):
    """Seconds to wait after the attempts-th consecutive failure: base * 2**(attempts-1), at most cap."""
    return min(cap, base * 2 ** (attempts - 1))


def relay_once(conn, send, base_delay=1.0, max_delay=60.0):
    """Deliver at most one due row. Returns None if none was due, else (event_id, destination, error)
    with error None on success.

    send(destination, event) -> HTTP status; 2xx marks the row sent, anything else or an exception
    is a failed attempt. conn must have no open transaction. Database errors propagate (the row
    stays due).
    """
    if conn.info.transaction_status != pq.TransactionStatus.IDLE:
        raise RuntimeError("relay_once needs a connection with no open transaction")
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(_CLAIM)
        row = cur.fetchone()
        if row is None:
            return None
        event_id, destination, payload, attempts = row
        try:
            status = send(destination, payload)
            error = None if 200 <= status < 300 else f"HTTP {status}"
        except Exception as exc:  # any send failure is a failed attempt; the row stays due
            error = f"{type(exc).__name__}: {exc}"[:1000]
        if error is None:
            cur.execute(
                "UPDATE outbox SET sent_at = clock_timestamp(), attempts = attempts + 1,"
                " last_error = NULL WHERE event_id = %s AND destination = %s",
                (event_id, destination),
            )
        else:
            cur.execute(
                "UPDATE outbox SET attempts = attempts + 1, last_error = %s,"
                " next_attempt_at = clock_timestamp() + make_interval(secs => %s)"
                " WHERE event_id = %s AND destination = %s",
                (error, float(backoff(attempts + 1, base_delay, max_delay)), event_id, destination),
            )
    return event_id, destination, error


def run(conn, send, stop, idle=0.5, base_delay=1.0, max_delay=60.0):
    """Relay loop: deliver due rows until stop (a threading.Event) is set; wait idle seconds when none is due."""
    while not stop.is_set():
        if relay_once(conn, send, base_delay, max_delay) is None:
            stop.wait(idle)


def http_sender(routes, timeout=5.0):
    """send() that POSTs the event as JSON to routes[destination] + '/events'; returns the status."""

    def send(destination, event):
        req = urllib.request.Request(
            routes[destination].rstrip("/") + "/events",
            data=json.dumps(event).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code

    return send
