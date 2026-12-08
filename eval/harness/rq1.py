"""RQ1: does deletion finish correctly, and can data return?   python -m harness.rq1 [seeds]

Each scenario starts from an empty stack, deletes through the coordinator and then asks the
verifier what is still there: residue_rows for users whose deletion was reported complete, and
rows_left_incomplete for users whose deletion never completed (never folded into a zero).
"""
import collections
import sys
import threading
import time
import uuid

import httpx

from . import stack, verifier
from . import workload as w

PAUSE_KEY = 424242


def ingest(service, msg_type, payload, msg_id=None) -> str:
    """What the receiver answered, e.g. "200 accepted" or "200 rejected"."""
    try:
        response = stack.http.post(stack.url(service, "/ingest"), json={"msg_type": msg_type, "payload": payload},
                                   headers={"X-Msg-Id": str(msg_id or uuid.uuid4())})
    except httpx.HTTPError:
        return "0 unreachable"
    status = response.json().get("status", "") if response.status_code == 200 else ""
    return f"{response.status_code} {status}".strip()


def queued(source, uid=None) -> list[dict]:
    """Copies of messages as they would travel on the wire."""
    rows = stack.query(source, "SELECT msg_id, dest_service, msg_type, payload FROM outbox ORDER BY created_at")
    return [r for r in rows if uid is None or r["payload"].get("user_id") == uid]


def deliver(messages, new_ids=False) -> list[str]:
    return [f"{m['dest_service']}: " + ingest(m["dest_service"], m["msg_type"], m["payload"],
                                               None if new_ids else m["msg_id"]) for m in messages]


def readable(inventory, deleted) -> int:
    """API reads that still return a deleted user's data."""
    paths = {"orders": "/orders/{}", "shipments": "/shipments/{}", "purchases": "/purchases/{}"}
    hits = 0
    for (service, table, record), (owner, _) in list(inventory.expected.items()):
        if owner in deleted and table in paths:
            hits += stack.http.get(stack.url(service, paths[table].format(record))).status_code == 200
    for uid in deleted:
        hits += stack.http.get(stack.url("marketing", f"/users/{uid}/profile")).status_code == 200
    return hits


def outcome(load, operations, requested: set[int]) -> dict:
    rows = w.wait_terminal(operations, timeout=60)
    done = w.completed_users(rows)
    try:
        stack.wait_drained()
        drained = True
    except TimeoutError:
        drained = False
    state = verifier.snapshot()
    left = verifier.residue(done, load.inventory.owner_of(), state)
    unfinished = verifier.residue(requested - done, load.inventory.owner_of(), state)
    damaged = verifier.collateral(load.inventory, set(load.users) - requested, state)
    return {
        "requested": len(requested),
        "completed": len(done),
        "drained": drained,
        "residue_rows": len(left),
        "residue_users": len({r["user_id"] for r in left}),
        "residue_by_table": collections.Counter(f"{r['service']}.{r['table']}" for r in left),
        "rows_left_incomplete": len(unfinished),
        "stale_writes": len(verifier.stale_writes()),
        "readable": readable(load.inventory, done),
        "collateral": sum(".profiles " not in p for p in damaged),
        "profile_drift": sum(".profiles " in p for p in damaged),
    }


def start(seed, n_users, per_user=1):
    stack.reset()
    load = w.Workload(seed)
    load.populate(n_users, per_user)
    verifier.install_audit()
    return load


def delete_and_wait(uid) -> str:
    operation = w.request_deletion(uid)
    w.wait_terminal([operation], timeout=60)
    return operation


# --- scenarios ------------------------------------------------------------------------------

def quiet(seed):
    load = start(seed, 6, 2)
    victims = load.rng.sample(load.users, 3)
    return outcome(load, [w.request_deletion(u) for u in victims], set(victims))


def delayed_message(seed, relay, source):
    """A message copy is in flight (relay stalled) while the deletion completes, then arrives."""
    load = start(seed, 2)
    victim = load.rng.choice(load.users)
    stack.control(relay, "pause")
    assert load.create_order(victim) == 201
    pending = "SELECT 1 FROM outbox WHERE status = 'pending'"
    stack.wait_for(lambda: stack.query(source, pending), what="a queued message")
    copies = [m for m in queued(source, victim)
              if stack.query(source, "SELECT 1 FROM outbox WHERE msg_id = %s AND status = 'pending'", (m["msg_id"],))]
    operation = delete_and_wait(victim)
    stack.control(relay, "restore")
    answers = deliver(copies)
    return outcome(load, [operation], {victim}) | {"answers": answers}


def delayed_from_shop(seed):
    return delayed_message(seed, "shop-relay", "shop")


def delayed_from_delivery(seed):
    return delayed_message(seed, "delivery-relay", "delivery")


def replay(seed, new_ids):
    """Already-delivered record-creation messages arrive again after deletion."""
    load = start(seed, 2)
    victim = load.rng.choice(load.users)
    copies = queued("shop", victim) + queued("delivery", victim)
    operation = delete_and_wait(victim)
    answers = deliver(copies, new_ids)
    return outcome(load, [operation], {victim}) | {"answers": answers}


def duplicate_message(seed):
    return replay(seed, new_ids=False)


def old_record_republished(seed):
    return replay(seed, new_ids=True)


def late_api_write(seed):
    load = start(seed, 2)
    victim = load.rng.choice(load.users)
    operation = delete_and_wait(victim)
    answers = [write(victim) for write in (load.create_order, load.create_shipment, load.create_purchase)]
    return outcome(load, [operation], {victim}) | {"answers": answers}


def paused_write(seed, service, table, write):
    """Hold a write just before commit (advisory lock in a trigger) and delete the user meanwhile."""
    load = start(seed, 2)
    victim = load.rng.choice(load.users)
    with stack.db(service) as conn:
        conn.execute(f"""CREATE OR REPLACE FUNCTION eval_pause() RETURNS trigger LANGUAGE plpgsql AS $$
                         BEGIN PERFORM pg_advisory_xact_lock_shared({PAUSE_KEY}); RETURN NULL; END $$""")
        conn.execute(f"CREATE TRIGGER eval_pause AFTER INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION eval_pause()")
    with stack.db(service) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (PAUSE_KEY,))
        answers = []
        writer = threading.Thread(target=lambda: answers.append(write(load, victim)))
        writer.start()
        stack.wait_for(lambda: stack.query(
            service, "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"), 5, what="paused write")
        operation = w.request_deletion(victim)
        time.sleep(2.5)  # long enough for the worker to reach this service; below its 5 s timeout
        waited = any(t["service_name"] == service and t["status"] != "completed" for t in w.targets([operation]))
        holder.execute("SELECT pg_advisory_unlock(%s)", (PAUSE_KEY,))
    writer.join()
    return outcome(load, [operation], {victim}) | {"delete_waited": waited, "answers": answers}


def message(msg_type, uid, record):
    base = {"user_id": uid, "order_id": record, "co_owner_ids": []}
    if msg_type == "purchase_created":
        return base | {"purchase_id": record, "product": w.product(uid, record), "source": "shop"}
    return base | {"shipment_id": record, "address": w.address(uid, record)}


def ingest_write(service, msg_type):
    def write(load, uid):
        record = next(load.ids)
        # Tell the verifier what this message would create, so its lineage rows and reads count.
        if msg_type == "purchase_created":
            load.inventory.purchase(uid, record)
        else:
            if service == "delivery":
                load.inventory.shipment(uid, record)
            load.inventory.expected["marketing", "delivery_events", record] = (uid, {})
        return ingest(service, msg_type, message(msg_type, uid, record))

    return write


PAUSED = {
    "paused_shop_order": ("shop", "outbox", w.Workload.create_order),
    "paused_delivery_api": ("delivery", "shipment_owners", w.Workload.create_shipment),
    "paused_delivery_ingest": ("delivery", "lineage", ingest_write("delivery", "shipment_created")),
    "paused_marketing_api": ("marketing", "purchase_owners", w.Workload.create_purchase),
    "paused_marketing_purchase": ("marketing", "lineage", ingest_write("marketing", "purchase_created")),
    "paused_marketing_event": ("marketing", "lineage", ingest_write("marketing", "shipment_created")),
}


def concurrent_traffic(seed):
    """Delete half the users while every write path stays busy, including redelivered old messages."""
    load = start(seed, 20)
    victims = load.rng.sample(load.users, 10)
    old = queued("shop") + queued("delivery")
    stop = threading.Event()
    statuses = collections.Counter()

    def traffic(n):
        rng = type(load.rng)(seed * 100 + n)
        while not stop.is_set():
            uid = rng.choice(load.users)
            kind = rng.choice(["order", "shipment", "purchase", "old"])
            if kind == "old":
                m = rng.choice([m for m in old if m["payload"]["user_id"] == uid])
                statuses[kind, ingest(m["dest_service"], m["msg_type"], m["payload"])] += 1
            else:
                statuses[kind, getattr(load, f"create_{kind}")(uid)] += 1
            time.sleep(0.15)

    threads = [threading.Thread(target=traffic, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    time.sleep(1)
    operations = []
    for uid in victims:
        operations.append(w.request_deletion(uid))
        time.sleep(0.3)
    time.sleep(3)
    stop.set()
    for t in threads:
        t.join()
    return outcome(load, operations, set(victims)) | {"writes": sum(statuses.values())}


SCENARIOS = {f.__name__: f for f in (
    quiet, delayed_from_shop, delayed_from_delivery, duplicate_message,
    old_record_republished, late_api_write)}
SCENARIOS |= {n: (lambda seed, a=a: paused_write(seed, *a)) for n, a in PAUSED.items()}
SCENARIOS["concurrent_traffic"] = concurrent_traffic


def main():
    seeds = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    only = sys.argv[2:]
    results = []
    for seed in range(seeds):
        for name, scenario in SCENARIOS.items():
            if only and name not in only:
                continue
            try:
                row = {"mode": stack.MODE, "seed": seed, "scenario": name} | scenario(seed)
            except Exception as error:  # a harness failure is recorded, never counted as a result
                row = {"mode": stack.MODE, "seed": seed, "scenario": name, "error": repr(error)}
            results.append(row)
            print(row, flush=True)
            if not only:
                stack.save(f"rq1_{stack.MODE}", results)
    stack.reset()


if __name__ == "__main__":
    main()
