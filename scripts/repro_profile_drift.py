"""Reproduce the Marketing profile lost update. Standard library only, synthetic data only.

From the repo root, on the branch to test:
    docker compose up -d --build
    python scripts/repro_profile_drift.py

Exit code 1 = drift reproduced, 0 = every profile matched purchase_owners.
"""
import json
import os
import random
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

URL = os.environ.get("MARKETING_URL", "http://127.0.0.1:8003")
COMPOSE = shlex.split(os.environ.get("COMPOSE", "docker compose"))


def sql(query):
    return subprocess.check_output(
        COMPOSE + ["exec", "-T", "marketing-db", "psql", "-U", "cascade", "-d", "marketing",
                   "-v", "ON_ERROR_STOP=1", "-Atq", "-c", query], text=True).strip()


def purchase(user_id, purchase_id):
    body = {"purchase_id": purchase_id, "user_id": user_id, "order_id": purchase_id,
            "product": f"p{purchase_id}", "source": "api"}
    request = urllib.request.Request(URL + "/purchases", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def wait_until_ready():
    """/health answers 200 only once Marketing is up (and, on newer branches, has caught up)."""
    deadline = time.monotonic() + 60
    while True:
        try:
            with urllib.request.urlopen(URL + "/health", timeout=5):
                return
        except OSError:  # refused, reset, timed out, or 503
            if time.monotonic() > deadline:
                raise SystemExit(f"Marketing is not ready at {URL}; is the stack up?")
            time.sleep(1)


def report(label, user_id):
    """Compare the stored profile with what purchase_owners says it should be."""
    stored = int(sql(f"SELECT count(*) FROM purchase_owners WHERE user_id = {user_id}"))
    newest = sql("SELECT p.product FROM purchase_owners po JOIN purchases p USING (purchase_id) "
                 f"WHERE po.user_id = {user_id} ORDER BY p.purchase_id DESC LIMIT 1")
    row = sql(f"SELECT purchase_count, last_product FROM profiles WHERE user_id = {user_id}")
    count, last = row.split("|") if row else ("0", "")
    ok = int(count) == stored and last == newest
    print(f"{label} user_id={user_id}: expected count={stored} last={newest} | "
          f"profile count={count} last={last} | {'ok' if ok else 'DRIFT'}", flush=True)
    return ok


def forced_interleaving():
    """Two purchases; the first is held open after writing the profile, before commit."""
    user_id, first = random.randrange(15 * 10**8, 19 * 10**8), random.randrange(10**9, 2 * 10**9)
    assert purchase(user_id, first) == 201  # profile row now exists
    sql("CREATE OR REPLACE FUNCTION repro_pause() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN PERFORM pg_sleep(5); RETURN NULL; END $$; "
        "CREATE OR REPLACE TRIGGER repro_pause AFTER UPDATE ON profiles FOR EACH ROW "
        f"WHEN (NEW.user_id = {user_id}) EXECUTE FUNCTION repro_pause()")
    try:
        codes = []
        writers = [threading.Thread(target=lambda n=n: codes.append(purchase(user_id, first + n)))
                   for n in (1, 2)]
        writers[0].start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:  # wait until writer 1 is inside its transaction
            if sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event = 'PgSleep'") != "0":
                break
        writers[1].start()
        for writer in writers:
            writer.join()
    finally:
        sql("DROP TRIGGER IF EXISTS repro_pause ON profiles; DROP FUNCTION IF EXISTS repro_pause()")
    assert codes == [201, 201], codes
    return report("forced interleaving", user_id)


def burst(trial):
    """The audit probe: 32 purchases for one new user, 16 at a time."""
    user_id, base = random.randrange(15 * 10**8, 19 * 10**8), random.randrange(10**9, 2 * 10**9)
    with ThreadPoolExecutor(16) as pool:
        codes = list(pool.map(lambda i: purchase(user_id, base + i), range(32)))
    return report(f"burst {trial} ({codes.count(201)}/32 accepted)", user_id)


wait_until_ready()
results = [forced_interleaving()] + [burst(trial) for trial in range(1, 6)]
print(f"{results.count(False)} of {len(results)} checks drifted")
sys.exit(0 if all(results) else 1)
