"""Test harness: a fresh PostgreSQL database per test, dropped afterwards.

Connection settings come from the libpq PG* environment variables set in compose.yaml (this directory).
Every connection is a separate backend, so threads in a test really race inside PostgreSQL.
"""
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from cascade_common import schema


class Database:
    def __init__(self, name):
        self.name = name
        self._conns = []

    def connect(self, autocommit=False):
        conn = psycopg.connect(dbname=self.name, autocommit=autocommit)
        self._conns.append(conn)
        return conn

    def close_all(self):
        for conn in self._conns:
            conn.close()


def _admin():
    return psycopg.connect(dbname="postgres", autocommit=True)


@pytest.fixture
def empty_db():
    """A brand-new database with no schema applied."""
    name = f"t_{uuid.uuid4().hex}"
    with _admin() as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    db = Database(name)
    try:
        yield db
    finally:
        # FORCE terminates this test's backends first, so a thread still blocked on a lock
        # (after a failed assertion) gets an error instead of hanging the run.
        with _admin() as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        db.close_all()


@pytest.fixture
def db(empty_db):
    """Fresh database with the lifecycle schema and a scratch table standing in for service data."""
    conn = empty_db.connect()
    schema.apply(conn, "lifecycle")
    conn.execute("CREATE TABLE t_data (user_id INTEGER NOT NULL, v INTEGER NOT NULL)")
    conn.commit()
    conn.close()
    return empty_db


@pytest.fixture
def make_db():
    """Factory: make_db(*schema_modules) -> a new Database (modules applied); all dropped after the test."""
    made = []

    def make(*modules):
        name = f"t_{uuid.uuid4().hex}"
        with _admin() as admin:
            admin.execute(f'CREATE DATABASE "{name}"')
        made.append(Database(name))
        if modules:
            conn = made[-1].connect()
            schema.apply(conn, *modules)
            conn.close()
        return made[-1]

    yield make
    for d in made:
        with _admin() as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{d.name}" WITH (FORCE)')
        d.close_all()


@pytest.fixture
def producer(make_db):
    """Producer DB: lifecycle + outbox, and t_order standing in for a business table."""
    d = make_db("lifecycle", "outbox")
    conn = d.connect()
    conn.execute("CREATE TABLE t_order (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL)")
    conn.commit()
    conn.close()
    return d


@pytest.fixture
def consumer(make_db):
    """Consumer DB (a separate database, as in deployment): lifecycle + inbox, and t_copy.

    t_copy has no unique key, so a second application of one event shows up as an extra row.
    """
    d = make_db("lifecycle", "inbox")
    conn = d.connect()
    conn.execute(
        "CREATE TABLE t_copy (event_id UUID NOT NULL, user_id INTEGER NOT NULL, v INTEGER NOT NULL)"
    )
    conn.commit()
    conn.close()
    return d


@pytest.fixture
def probe(db):
    """Autocommit connection for observing locks; every query sees live state."""
    return db.connect(autocommit=True)


@pytest.fixture
def pool():
    ex = ThreadPoolExecutor(max_workers=4)
    yield ex
    # Do not wait: a thread may still be blocked on a lock; the db teardown unblocks it.
    ex.shutdown(wait=False, cancel_futures=True)


def wait_blocked_by(probe_conn, waiter_pid, blocker_pid, timeout=10.0):
    """Return once waiter_pid is waiting on a lock held by blocker_pid (per pg_blocking_pids).

    This observes the lock graph; the short poll interval only bounds how quickly we notice.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = probe_conn.execute("SELECT pg_blocking_pids(%s)", (waiter_pid,)).fetchone()
        if blocker_pid in row[0]:
            return
        time.sleep(0.01)
    raise AssertionError(f"backend {waiter_pid} never blocked on {blocker_pid}")
