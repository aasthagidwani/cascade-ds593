"""PASS/FAIL version of the audit probes for D3 and D4. Exit 0 = every check passed.

    python -m harness.check [d3|d4]
"""
import collections
import sys
import threading

from . import audit_probe, audit_probe2, stack, verifier
from . import workload as w

post = audit_probe2.post
KEY = audit_probe.KEY
failed = []


def verdict(name, ok, detail):
    if not ok:
        failed.append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}", flush=True)


# --- D3: a forwarded record reuses the ID of another user's record ---------------------------

STORED = {  # where the copy lands -> (service, query for rows holding user N's text with their owners)
    "shipment": ("delivery", "SELECT s.shipment_id AS id, s.user_id, s.address AS value, o.user_id AS owner "
                             "FROM shipments s LEFT JOIN shipment_owners o USING (shipment_id) WHERE s.address LIKE %s"),
    "purchase": ("marketing", "SELECT p.purchase_id AS id, p.user_id, p.product AS value, o.user_id AS owner "
                              "FROM purchases p LEFT JOIN purchase_owners o USING (purchase_id) WHERE p.product LIKE %s"),
}


def attempted(service):
    return not stack.query(service, "SELECT 1 FROM outbox WHERE status = 'pending' AND attempts = 0")


def rows_of(kind, uid):
    service, sql = STORED[kind]
    return stack.query(service, sql, (f"CNRY{uid}Z%",))


def d3(name, setup, kinds):
    stack.reset()
    setup()
    post("shop", "/users", {"user_id": 2, "name": "CNRY2Z"})
    status = post("shop", "/orders", {"order_id": 7, "user_id": 2, "product": "CNRY2Z item",
                                      "address": "CNRY2Z 2 Example St"})
    stack.wait_for(lambda: attempted("shop"), 60, what="shop relay")
    stack.wait_for(lambda: attempted("delivery"), 60, what="delivery relay")
    merged = [k for k in kinds if any(r["owner"] == 2 for r in rows_of(k, 1))]
    verdict(f"D3 {name} no merge", not merged,
            f"user 2's order -> {status}; user 2 is now an owner of user 1's {merged or 'nothing'}")

    rows = w.wait_terminal([w.request_deletion(1)], 60)
    completed = all(r["status"] == "completed" for r in rows)
    try:
        stack.wait_drained(45)  # a fix may leave the message retrying until user 1 is gone
    except TimeoutError:
        pass
    left = verifier.residue({1})
    tables = dict(collections.Counter(f"{r['service']}.{r['table']}" for r in left))
    detail = f"deletion completed={completed}; rows still holding user 1's data: {len(left)} {tables}"
    for kind in kinds:
        detail += "".join(f"; {kind} {r['id']} user_id={r['user_id']} {r['value']!r}" for r in rows_of(kind, 1))
    verdict(f"D3 {name} deletion", completed and not left, detail)
    missing = [k for k in kinds if not any(r["owner"] == 2 for r in rows_of(k, 2))]
    verdict(f"D3 {name} user 2 keeps own copy", not missing, f"user 2's copy missing: {missing or 'none'}")


def direct_shipment():
    post("delivery", "/shipments", {"shipment_id": 7, "user_id": 1, "order_id": 7, "address": "CNRY1Z 1 Example St"})


def direct_purchase():
    post("marketing", "/purchases", {"purchase_id": 7, "user_id": 1, "order_id": 7, "product": "CNRY1Z item",
                                     "source": "api"})


def reused_order_id():
    """No direct write. Shop has finished deleting user 1; delivery and marketing have not yet."""
    post("shop", "/users", {"user_id": 1, "name": "CNRY1Z"})
    post("shop", "/orders", {"order_id": 7, "user_id": 1, "product": "CNRY1Z item", "address": "CNRY1Z 1 Example St"})
    stack.wait_drained()
    audit_probe.code("DELETE", "shop", "/users/1")


# --- D4: both owners of one record are deleted at the same time ------------------------------

def d4_result(name, service, table, extra=""):
    rows = stack.query(service, f"SELECT * FROM {table}")
    verdict(name, not rows and "answers" not in extra,
            f"both owners deleted, rows left in {service}.{table}: {rows}{extra}")


def d4_commit_time(service, path, body, table, owners):
    """Same race as audit_probe, but both are held at COMMIT, wherever the fix puts its statements."""
    stack.reset()
    audit_probe.code("POST", service, path, json=body, headers={"X-Msg-Id": "00000000-0000-4000-8000-000000000001"})
    with stack.db(service) as conn:
        conn.execute(f"""CREATE OR REPLACE FUNCTION eval_pause() RETURNS trigger LANGUAGE plpgsql AS $$
                         BEGIN PERFORM pg_advisory_xact_lock_shared({KEY}); RETURN NULL; END $$""")
        conn.execute(f"CREATE CONSTRAINT TRIGGER eval_pause AFTER DELETE ON {owners} "
                     "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION eval_pause()")
    answers = {}
    with stack.db(service) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (KEY,))
        threads = [threading.Thread(target=lambda u=u: answers.__setitem__(
            u, audit_probe.code("DELETE", service, f"/users/{u}"))) for u in (1, 2)]
        for t in threads:
            t.start()
        try:  # times out, harmlessly, if the fix makes the second deletion wait for the first
            stack.wait_for(lambda: stack.query(
                service, "SELECT count(*) AS n FROM pg_locks WHERE locktype='advisory' AND NOT granted")[0]["n"] == 2, 8)
        except TimeoutError:
            pass
        holder.execute("SELECT pg_advisory_unlock(%s)", (KEY,))
        for t in threads:
            t.join()
    bad = "" if set(answers.values()) == {200} else f"; answers={answers}"
    d4_result(f"D4 {service}.{table} (held at commit)", service, table, bad)


SHIPMENT = {"shipment_id": 1, "user_id": 1, "order_id": 1, "address": "SYNTH 1 Example St", "co_owner_ids": [2]}
PURCHASE = {"purchase_id": 1, "user_id": 1, "order_id": 1, "product": "SYNTH item", "source": "api",
            "co_owner_ids": [2]}
D4 = [("delivery", "/shipments", SHIPMENT, "shipments", "shipment_owners"),
      ("marketing", "/purchases", PURCHASE, "purchases", "purchase_owners"),
      ("marketing", "/ingest", {"msg_type": "shipment_created", "payload": SHIPMENT},
       "delivery_events", "delivery_event_owners")]


def main():
    only = sys.argv[1:] or ["d3", "d4"]
    if "d3" in only:
        d3("direct shipment", direct_shipment, ["shipment"])
        d3("direct purchase", direct_purchase, ["purchase"])
        d3("reused order id", reused_order_id, ["shipment", "purchase"])
    if "d4" in only:
        for case in D4[:2]:  # the original audit probe, unchanged
            audit_probe.co_owner_race(*case, case[3])
            d4_result(f"D4 {case[0]}.{case[3]} (original probe)", case[0], case[3])
        for case in D4:
            d4_commit_time(*case)
    stack.reset()
    print(f"\n{len(failed)} checks failed" if failed else "\nall checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
