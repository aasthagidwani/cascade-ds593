"""PASS/FAIL checks for D1, D2 and the shop variant of D4. Exit 0 = every check passed.

    python -m harness.check_shop

D1/D2 start from an order stored BEFORE the fix: primary owner 1, co-owner 2, and no shop user 2
(inserted directly, because POST /orders now refuses it). Synthetic data only.
"""
import threading
import time

import httpx

from . import audit_probe, stack
from . import workload as w

KEY = audit_probe.KEY
failed = []


def verdict(name, ok, detail):
    if not ok:
        failed.append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}", flush=True)


def code(method, service, path, **kw):
    try:
        return httpx.request(method, stack.url(service, path), timeout=15, **kw).status_code
    except httpx.HTTPError as error:
        return type(error).__name__


def legacy_order():
    stack.reset()
    code("POST", "shop", "/users", json={"user_id": 1, "name": "synthetic"})
    with stack.db("shop") as conn:
        conn.execute("INSERT INTO orders (order_id, user_id, product, address) VALUES (1, 1, 'p', 'a')")
        conn.execute("INSERT INTO order_owners (order_id, user_id) VALUES (1, 1), (1, 2)")


def d1():
    stack.reset()
    code("POST", "shop", "/users", json={"user_id": 1, "name": "synthetic"})
    status = code("POST", "shop", "/orders", json={"order_id": 1, "user_id": 1, "product": "p", "address": "a",
                                                    "co_owner_ids": [2]})
    stored = stack.query("shop", "SELECT (SELECT count(*) FROM orders) AS orders, (SELECT count(*) FROM outbox) AS outbox")[0]
    verdict("D1 unknown co-owner rejected at creation", status == 404 and not any(stored.values()),
            f"POST /orders -> {status}; rows stored {dict(stored)}")

    legacy_order()
    rows = w.wait_terminal([w.request_deletion(1)], 60)
    done = all(r["status"] == "completed" for r in rows)
    left = stack.query("shop", "SELECT (SELECT count(*) FROM orders) AS orders, "
                               "(SELECT count(*) FROM order_owners) AS owners")[0]
    verdict("D1 legacy order with a missing co-owner is deletable", done and not any(left.values()),
            f"deletion completed={done}; shop rows left {dict(left)}; targets "
            f"{[(r['service_name'] if 'service_name' in r else r.get('service'), r['status'], r.get('attempts')) for r in rows]}")


def d2():
    legacy_order()
    stack.control("shop", "kill", down=25)
    op = w.request_deletion(1)
    began = time.monotonic()
    served = None
    while time.monotonic() - began < 120:
        if code("POST", "shop", "/users", json={"user_id": 100, "name": "unrelated"}) == 201:
            served = time.monotonic() - began
            break
        time.sleep(1)
    verdict("D2 restarted shop serves unrelated requests", served is not None,
            "first unrelated POST /users -> 201 after " + (f"{served:.0f} s" if served else "never (120 s)"))
    rows = w.wait_terminal([op], 90)
    done = all(r["status"] == "completed" for r in rows)
    left = stack.query("shop", "SELECT count(*) AS n FROM orders")[0]["n"]
    verdict("D2 pending deletion completes after the restart", done and left == 0,
            f"deletion completed={done}; shop orders left {left}")


def shop_d4():
    """Both owners of one shop order are deleted at once; both held just before commit."""
    stack.reset()
    for uid in (1, 2):
        code("POST", "shop", "/users", json={"user_id": uid, "name": "synthetic"})
    print("order:", code("POST", "shop", "/orders", json={"order_id": 1, "user_id": 1, "product": "p",
                                                         "address": "a", "co_owner_ids": [2]}), flush=True)
    with stack.db("shop") as conn:
        conn.execute("""CREATE OR REPLACE FUNCTION eval_pause() RETURNS trigger LANGUAGE plpgsql AS $$
                        BEGIN IF NEW.status = 'deleted' THEN PERFORM pg_advisory_xact_lock_shared(%d);
                        END IF; RETURN NEW; END $$""" % KEY)
        conn.execute("CREATE TRIGGER eval_pause BEFORE UPDATE ON user_state "
                     "FOR EACH ROW EXECUTE FUNCTION eval_pause()")
    answers = {}
    with stack.db("shop") as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (KEY,))
        threads = [threading.Thread(target=lambda u=u: answers.__setitem__(u, code("DELETE", "shop", f"/users/{u}")))
                   for u in (1, 2)]
        for t in threads:
            t.start()
        both_paused = False
        try:
            stack.wait_for(lambda: stack.query(
                "shop", "SELECT count(*) AS n FROM pg_locks WHERE locktype='advisory' AND NOT granted")[0]["n"] == 2,
                8, what="both deletes paused")
            both_paused = True
            print("both deletes reached the commit point concurrently", flush=True)
        except TimeoutError as error:
            print(f"{error} (one deletion waits for the other or failed: see the answers)", flush=True)
        holder.execute("SELECT pg_advisory_unlock(%s)", (KEY,))
        for t in threads:
            t.join()
    with stack.db("shop") as conn:
        conn.execute("DROP TRIGGER eval_pause ON user_state")
    first = dict(answers)
    retry = {u: code("DELETE", "shop", f"/users/{u}") for u in (1, 2)}
    left = stack.query("shop", "SELECT (SELECT count(*) FROM orders) AS orders, "
                               "(SELECT count(*) FROM order_owners) AS owners")[0]
    overlapped = both_paused or any(answer != 200 for answer in first.values())  # else the race never happened
    verdict("shop D4 order removed once both owners are deleted (retry allowed)",
            overlapped and not any(left.values()) and set(retry.values()) == {200},
            f"overlap {'seen' if overlapped else 'NOT seen'}; first answers {first}; retry answers {retry}; "
            f"shop rows left {dict(left)}")


def main():
    d1()
    d2()
    shop_d4()
    stack.reset()
    print("all checks passed" if not failed else f"{len(failed)} checks failed: {failed}")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
