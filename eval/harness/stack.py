"""Access to the running stack: HTTP, direct database connections, process control, reset."""
import json
import os
import pathlib
import time

import httpx
import psycopg
from psycopg.rows import dict_row

MODE = os.environ.get("EVAL_MODE", "unset")
SERVICES = ("shop", "delivery", "marketing")
DATABASES = SERVICES + ("coordinator",)
PROCESSES = DATABASES + ("shop-relay", "delivery-relay", "coordinator-worker")
RESULTS = pathlib.Path(__file__).resolve().parent.parent / "results"

http = httpx.Client(timeout=10.0)


def url(service: str, path: str) -> str:
    return f"http://{service}:8000{path}"


def db(service: str, **kwargs) -> psycopg.Connection:
    kwargs.setdefault("autocommit", True)
    kwargs.setdefault("row_factory", dict_row)
    return psycopg.connect(
        host=f"{service}-db", user="cascade", password="local_dev_only", dbname=service, **kwargs
    )


def query(service: str, sql: str, params=None) -> list[dict]:
    with db(service) as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if cur.description else []


def control(process: str, action: str, down: float | None = None):
    """action: kill (down=None stays dead) | pause | restore."""
    params = {} if down is None else {"down": down}
    http.post(f"http://{process}:9100/{action}", params=params).raise_for_status()


def wait_for(check, timeout: float = 30.0, interval: float = 0.1, what: str = "condition"):
    deadline = time.monotonic() + timeout
    while True:
        result = check()
        if result:
            return result
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out waiting for {what}")
        time.sleep(interval)


def healthy(service: str) -> bool:
    try:
        return http.get(url(service, "/health"), timeout=2.0).status_code == 200
    except httpx.HTTPError:
        return False


def tables(service: str) -> list[str]:
    return [r["tablename"] for r in query(
        service, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")]


def reset():
    """Stop all in-flight work, drop harness triggers, empty every table, start every process.

    A request whose client timed out keeps running in the service, so processes are killed and their
    database sessions ended first; otherwise it can write into the next trial.
    """
    for process in PROCESSES:
        control(process, "kill")
    for service in DATABASES:
        with db(service) as conn:
            conn.execute("SELECT pg_terminate_backend(pid, 10000) FROM pg_stat_activity "
                         "WHERE datname = current_database() AND pid <> pg_backend_pid()")
            conn.execute("DROP FUNCTION IF EXISTS eval_pause() CASCADE")
            conn.execute("DROP FUNCTION IF EXISTS eval_audit() CASCADE")
            conn.execute("DROP TABLE IF EXISTS eval_stale")
        names = ", ".join(tables(service))
        with db(service) as conn:
            conn.execute(f"TRUNCATE {names} CASCADE")
    for process in PROCESSES:
        control(process, "restore")
    for service in DATABASES:
        wait_for(lambda: healthy(service), what=f"{service} health")


def drained() -> bool:
    """No queued message is still waiting to be forwarded."""
    return not any(
        query(s, "SELECT 1 FROM outbox WHERE status = 'pending' LIMIT 1") for s in ("shop", "delivery")
    )


def wait_drained(timeout: float = 90.0):
    # Twice in a row: delivery enqueues its message while shop's is still being marked sent.
    def check():
        if not drained():
            return False
        time.sleep(0.3)
        return drained()

    wait_for(check, timeout, 0.2, "outboxes to drain")


def save(name: str, data):
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"{name}.json").write_text(json.dumps(data, indent=1, default=str) + "\n")
    if MODE == "final":  # record which application commit these results measured
        ref = RESULTS.parent / ".build" / "FINAL_REF"
        (RESULTS / "FINAL_REF").write_text(ref.read_text())
