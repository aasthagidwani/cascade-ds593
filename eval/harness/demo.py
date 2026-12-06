"""Live demo: an offline service catches up with a deletion, and an old message is rejected.

python -m harness.demo [outage_seconds]     (40 s outlasts main's ~30 s retry window)
"""
import sys
import time
import uuid

from . import rq1, stack, verifier
from . import workload as w


def show(title, uid, load):
    left = verifier.residue({uid}, load.inventory.owner_of())
    counts = {}
    for row in left:
        counts[f"{row['service']}.{row['table']}"] = counts.get(f"{row['service']}.{row['table']}", 0) + 1
    print(f"  [verifier] {title}: {len(left)} rows" + (f" {counts}" if counts else ""), flush=True)


def status(operation):
    return {t["service_name"]: f"{t['status']} ({t['attempts']} attempts)" for t in w.targets([operation])}


def main():
    outage = int(sys.argv[1]) if len(sys.argv) > 1 else 40
    stack.reset()
    load = w.Workload(1)
    load.populate(2, 2)
    uid = 1
    print(f"mode {stack.MODE}\n1. user {uid} placed orders; copies reached delivery and marketing")
    show("data of user 1", uid, load)

    print("2. one more order, its message to delivery is delayed on the network")
    stack.control("shop-relay", "pause")
    load.create_order(uid)
    delayed = [m for m in rq1.queued("shop", uid) if m["dest_service"] == "delivery"][-1]

    print(f"3. marketing goes offline for {outage} s; user 1 asks for deletion")
    stack.control("marketing", "kill")
    operation = w.request_deletion(uid)
    stack.control("shop-relay", "restore")
    started = time.monotonic()
    while time.monotonic() - started < outage:
        time.sleep(min(10, outage))
        print(f"  t={time.monotonic() - started:4.0f}s {status(operation)}", flush=True)

    print("4. marketing comes back")
    stack.control("marketing", "restore")
    stack.wait_for(lambda: stack.healthy("marketing"), what="marketing")
    w.wait_terminal([operation], timeout=60)
    print(f"  {status(operation)}")
    show("data of user 1", uid, load)

    print("5. the delayed message finally arrives at delivery")
    response = stack.http.post(stack.url("delivery", "/ingest"), json={
        "msg_type": delayed["msg_type"], "payload": delayed["payload"]},
        headers={"X-Msg-Id": str(uuid.uuid4() if stack.MODE == "unset" else delayed["msg_id"])})
    print(f"  delivery answered {response.status_code} {response.json()}")
    time.sleep(3)
    show("data of user 1", uid, load)
    damaged = verifier.collateral(load.inventory, {2})
    print(f"  [verifier] other user's records missing or changed: {len(damaged)}")


if __name__ == "__main__":
    main()
