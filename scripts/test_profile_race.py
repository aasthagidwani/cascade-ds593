
"""Regression test for the Marketing profile lost update.

Two purchases for the same user must not overwrite the derived profile with a stale
purchase_count or last_product. Checks a forced interleaving (a temporary trigger holds
the first writer open after its profile write, before commit) and concurrent bursts for
fresh users. Standard library only; run from the repo root against the compose stack.

Exit code 0 = every profile matched purchase_owners/purchases, 1 = drift or error.
"""
import json
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

MARKETING = "http://127.0.0.1:8003"

# Reserved id ranges, apart from every other test: users 600,000,000-600,899,999,
# purchases 700,000,000-789,999,999. A random slot keeps reruns on the same stack apart.
SLOT = secrets.randbelow(90_000)
USER_BASE = 600_000_000 + SLOT * 10
PURCHASE_BASE = 700_000_000 + SLOT * 1000

BURSTS = 5
BURST_SIZE = 32
BURST_WORKERS = 16

FUNCTION = f"profile_race_pause_{SLOT}"
TRIGGER = f"profile_race_pause_{SLOT}"


def sql(query):
    return subprocess.check_output(
        [
            "docker", "compose", "exec", "-T", "marketing-db",
            "psql", "-U", "cascade", "-d", "marketing",
            "-v", "ON_ERROR_STOP=1", "-Atq", "-c", query,
        ],
        text=True,
    ).strip()


def purchase(user_id, purchase_id):
    body = {
        "purchase_id": purchase_id,
        "user_id": user_id,
        "order_id": purchase_id,
        "product": f"p{purchase_id}",
        "source": "profile-race-test",
    }
    req = urllib.request.Request(
        MARKETING + "/purchases",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def wait_for_health():
    for _ in range(60):
        try:
            with urllib.request.urlopen(MARKETING + "/health", timeout=5) as response:
                if response.status == 200:
                    return
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError("marketing health did not become ready within 60 seconds")


def check_profile(label, user_id):
    """Compare the stored profile with what purchase_owners and purchases say it should be."""
    expected_count = sql(f"SELECT count(*) FROM purchase_owners WHERE user_id = {user_id}")
    expected_last = sql(
        "SELECT p.product FROM purchase_owners po JOIN purchases p USING (purchase_id) "
        f"WHERE po.user_id = {user_id} ORDER BY p.purchase_id DESC LIMIT 1"
    )
    row = sql(f"SELECT purchase_count, last_product FROM profiles WHERE user_id = {user_id}")
    count, last = row.split("|") if row else ("0", "")

    expected = f"count={expected_count} last={expected_last}"
    actual = f"count={count} last={last}"
    if count == expected_count and last == expected_last:
        print(f"PASS: {label} user_id={user_id} profile matches ({actual})", flush=True)
        return True
    print(f"FAIL: {label} user_id={user_id} profile drifted (expected '{expected}', got '{actual}')", flush=True)
    return False


def check_codes(label, codes, expected):
    if codes == expected:
        print(f"PASS: {label} ({len(codes)} accepted)", flush=True)
        return True
    print(f"FAIL: {label} (expected all 201, got {codes})", flush=True)
    return False


def forced_interleaving():
    """Writer 1 is held open after writing the profile, before commit; writer 2 starts
    meanwhile. Without serialization writer 2 counts before writer 1 commits."""
    user_id = USER_BASE
    first = PURCHASE_BASE
    if not check_codes("forced interleaving setup purchase", [purchase(user_id, first)], [201]):
        return False  # the profile row now exists, so the trigger below fires on UPDATE

    sql(
        f"CREATE OR REPLACE FUNCTION {FUNCTION}() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN PERFORM pg_sleep(5); RETURN NULL; END $$; "
        f"CREATE OR REPLACE TRIGGER {TRIGGER} AFTER UPDATE ON profiles FOR EACH ROW "
        f"WHEN (NEW.user_id = {user_id}) EXECUTE FUNCTION {FUNCTION}()"
    )
    try:
        codes = {}

        def write(n):
            codes[n] = purchase(user_id, first + n)

        writer_1 = threading.Thread(target=write, args=(1,))
        writer_2 = threading.Thread(target=write, args=(2,))
        writer_1.start()

        paused = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:  # wait until writer 1 is inside its transaction
            if sql("SELECT count(*) FROM pg_stat_activity "
                   "WHERE datname = 'marketing' AND wait_event = 'PgSleep'") != "0":
                paused = True
                break
            time.sleep(0.05)

        writer_2.start()
        writer_1.join()
        writer_2.join()
    finally:
        sql(f"DROP TRIGGER IF EXISTS {TRIGGER} ON profiles; DROP FUNCTION IF EXISTS {FUNCTION}()")

    trigger_left = sql(f"SELECT count(*) FROM pg_trigger WHERE tgname = '{TRIGGER}'")
    ok = True
    if paused:
        print("PASS: forced interleaving held writer 1 open before commit", flush=True)
    else:
        print("FAIL: forced interleaving never saw writer 1 paused in its transaction", flush=True)
        ok = False
    ok &= check_codes("forced interleaving purchases", [codes.get(1), codes.get(2)], [201, 201])
    if trigger_left == "0":
        print("PASS: temporary trigger removed", flush=True)
    else:
        print(f"FAIL: temporary trigger removed (expected '0', got '{trigger_left}')", flush=True)
        ok = False
    return check_profile("forced interleaving", user_id) and ok


def burst(trial):
    """BURST_SIZE purchases for one fresh user, BURST_WORKERS at a time."""
    user_id = USER_BASE + trial
    base = PURCHASE_BASE + trial * 100
    with ThreadPoolExecutor(BURST_WORKERS) as pool:
        codes = list(pool.map(lambda i: purchase(user_id, base + i), range(BURST_SIZE)))
    ok = check_codes(f"burst {trial} purchases", codes, [201] * BURST_SIZE)
    return check_profile(f"burst {trial}", user_id) and ok


def main():
    wait_for_health()
    print(f"profile race test: users from {USER_BASE}, purchases from {PURCHASE_BASE}", flush=True)
    results = [forced_interleaving()] + [burst(trial) for trial in range(1, BURSTS + 1)]
    failed = results.count(False)
    if failed:
        print(f"FAIL: profile race test ({failed} of {len(results)} checks drifted or failed)")
        return 1
    print(f"PASS: profile race test completed ({len(results)} checks)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"FAIL: profile race test error: {exc!r}")
        sys.exit(1)
