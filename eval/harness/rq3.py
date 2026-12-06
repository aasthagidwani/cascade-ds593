"""RQ3: what does enforcement cost?   python -m harness.rq3 <repetition> [--deletions-only]

Without the flag: request latency and throughput (rq3_<mode>_<n>.json). With it: deletion cost and
metadata size on freshly seeded data (rq3del_<mode>_<n>.json), so load tests cannot inflate them.

Run alone (no other stack under load), alternating B (guards off) and C (guards on) per repetition.
Relays are stopped so each operation is measured by itself. Seeded per repetition.
Load levels: closed loop with 8 clients (throughput), and open loop at fixed rates (latency is
measured from the scheduled send time, so queueing is not hidden).
"""
import itertools
import platform
import statistics
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

from . import stack
from . import workload as w
from .rq1 import message

CONFIGS = [(1000, 1), (1000, 5), (10000, 1), (10000, 5)]  # (users, records per user)
LOADS = ["closed8", "open25", "open100"]
SECONDS, WARMUP, DELETIONS = 4.0, 1.0, 20

local = threading.local()


def client() -> httpx.Client:
    if not hasattr(local, "client"):
        local.client = httpx.Client(timeout=30.0)
    return local.client


def operations(load, rng):
    """name -> function returning True on success."""
    users = load.users
    orders = [key[2] for key in load.inventory.expected if key[1] == "orders"]

    def create_order():
        uid, oid = rng.choice(users), next(load.ids)
        return client().post(stack.url("shop", "/orders"), json={
            "order_id": oid, "user_id": uid, "product": w.product(uid, oid), "address": w.address(uid, oid),
        }).status_code == 201

    def forward(service, msg_type):
        def run():
            uid, record = rng.choice(users), next(load.ids)
            response = client().post(stack.url(service, "/ingest"), headers={"X-Msg-Id": str(uuid.uuid4())},
                                     json={"msg_type": msg_type, "payload": message(msg_type, uid, record)})
            return response.status_code == 200 and response.json()["status"] == "accepted"

        return run

    def read(service, path, keys):
        return lambda: client().get(stack.url(service, path.format(rng.choice(keys)))).status_code == 200

    return {
        "create_order": create_order,
        "forward_delivery": forward("delivery", "shipment_created"),
        "forward_marketing": forward("marketing", "purchase_created"),
        "read_order": read("shop", "/orders/{}", orders),
        "read_profile": read("marketing", "/users/{}/profile", users),
    }


def measure(operation, level) -> dict:
    latencies, errors = [], []
    start = time.perf_counter()
    measured_from, end = start + WARMUP, start + WARMUP + SECONDS

    def one(scheduled):
        try:
            ok = operation()
        except httpx.HTTPError:
            ok = False
        done = time.perf_counter()
        if scheduled >= measured_from:
            (latencies if ok else errors).append((done - scheduled) * 1000)

    if level == "closed8":
        def loop():
            while (now := time.perf_counter()) < end:
                one(now)

        threads = [threading.Thread(target=loop) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    else:
        rate = int(level.removeprefix("open"))
        with ThreadPoolExecutor(max_workers=64) as pool:
            for i in itertools.count():
                scheduled = start + i / rate
                if scheduled >= end:
                    break
                time.sleep(max(0.0, scheduled - time.perf_counter()))
                pool.submit(one, scheduled)
    elapsed = time.perf_counter() - measured_from
    cuts = statistics.quantiles(latencies, n=100) if len(latencies) > 1 else [0] * 99
    return {"count": len(latencies), "errors": len(errors), "throughput": round(len(latencies) / elapsed, 1),
            "p50_ms": round(cuts[49], 2), "p95_ms": round(cuts[94], 2)}


def deletion_cost(load, rng) -> dict:
    """Direct per-service cleanup latency, then end-to-end completion through the coordinator."""
    victims = rng.sample(load.users, DELETIONS * 2)
    direct = {}
    for service in stack.SERVICES:
        times = []
        for uid in victims[:DELETIONS]:
            began = time.perf_counter()
            ok = client().delete(stack.url(service, f"/users/{uid}")).status_code == 200
            assert ok, f"delete {uid} on {service}"
            times.append((time.perf_counter() - began) * 1000)
        direct[service] = round(statistics.median(times), 2)
    ids = [w.request_deletion(u) for u in victims[DELETIONS:]]
    rows = w.wait_terminal(ids, timeout=300)
    seconds = [max(r["completed"] for r in rows if r["operation_id"] == i) - rows_created
               for i in ids if all(r["status"] == "completed" for r in rows if r["operation_id"] == i)
               for rows_created in [next(r["created"] for r in rows if r["operation_id"] == i)]]
    return {"direct_median_ms": direct, "completed": len(seconds), "requested": len(ids),
            "median_s": round(statistics.median(seconds), 3) if seconds else None,
            "max_s": round(max(seconds), 3) if seconds else None,
            "requests_per_deletion": round(sum(r["attempts"] for r in rows) / len(ids), 2)}


def metadata_bytes() -> dict:
    tables = {"user_state", "processed_messages", "lineage", "deletion_tasks", "deletion_targets"}
    return {
        f"{s}.{t}": stack.query(s, "SELECT pg_total_relation_size(%s::regclass) AS n", (t,))[0]["n"]
        for s in stack.DATABASES for t in stack.tables(s) if t in tables
    }


def main():
    repetition = int(sys.argv[1])
    deletions_only = "--deletions-only" in sys.argv
    results = []
    for users, records in CONFIGS:
        stack.reset()
        load = w.Workload(repetition)
        load.bulk_seed(users, records)
        stack.control("shop-relay", "kill")
        stack.control("delivery-relay", "kill")
        rng = load.rng
        base = {"mode": stack.MODE, "repetition": repetition, "users": users, "records": records}
        if deletions_only:
            row = base | {"op": "delete", "metadata_bytes": metadata_bytes()} | deletion_cost(load, rng)
            results.append(row)
            print({k: v for k, v in row.items() if k != "metadata_bytes"}, flush=True)
        else:
            for name, operation in operations(load, rng).items():
                for level in LOADS:
                    row = base | {"op": name, "load": level} | measure(operation, level)
                    results.append(row)
                    print(row, flush=True)
        name = "rq3del" if deletions_only else "rq3"
        stack.save(f"{name}_{stack.MODE}_{repetition}", {"host": platform.platform(), "rows": results})
    stack.reset()


if __name__ == "__main__":
    main()
