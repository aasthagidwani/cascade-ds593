"""RQ2: what happens when services fail?   python -m harness.rq2 [seeds] [fault ...]

Per trial: 30 users, 10 deletions, one fault. Completion is judged 120 s after the fault stops.
Times come from the coordinator database's clock.
"""
import sys
import time

from . import rq1, stack, verifier
from . import workload as w

DEADLINE = 120.0
USERS, RECORDS, DELETIONS = 30, 2, 10


def now() -> float:
    return stack.query("coordinator", "SELECT extract(epoch FROM clock_timestamp())::float8 AS t")[0]["t"]


def outage(seconds):
    def fault(load, victims, seed):
        service = stack.SERVICES[seed % 3]
        stack.control(service, "kill", down=seconds)
        end = now() + seconds
        return [w.request_deletion(u) for u in victims], end, service

    return fault


def timeout_fault(load, victims, seed):
    """The service accepts connections but never answers."""
    service = stack.SERVICES[seed % 3]
    stack.control(service, "pause")
    operations = [w.request_deletion(u) for u in victims]
    time.sleep(15)
    stack.control(service, "restore")
    return operations, now(), service


def duplicate_messages(load, victims, seed):
    """Every deletion is requested twice and delivered creation messages arrive again."""
    copies = [m for u in victims for m in rq1.queued("shop", u) + rq1.queued("delivery", u)]
    operations = [w.request_deletion(u) for u in victims for _ in range(2)]
    rq1.deliver(copies)
    return operations, now(), None


def coordinator_restart(load, victims, seed):
    """Kill the coordinator and worker while a request is in flight."""
    service = stack.SERVICES[seed % 3]
    stack.control(service, "pause")
    operations = [w.request_deletion(u) for u in victims]
    time.sleep(2)
    stack.control("coordinator-worker", "kill", down=5)
    stack.control("coordinator", "kill", down=5)
    end = now() + 5
    stack.control(service, "restore")
    return operations, end, service


def crash_before_ack(load, victims, seed):
    """Each service commits its first cleanup, then dies without answering."""
    for service in stack.SERVICES:
        stack.http.post(stack.url(service, "/_eval/crash-next-delete")).raise_for_status()
    return [w.request_deletion(u) for u in victims], now(), "all"


FAULTS = {
    "outage_5s": outage(5), "outage_15s": outage(15), "outage_30s": outage(30), "outage_60s": outage(60),
    "timeout_15s": timeout_fault, "duplicates": duplicate_messages,
    "coordinator_restart": coordinator_restart, "crash_before_ack": crash_before_ack,
}


def trial(name, seed) -> dict:
    stack.reset()
    load = w.Workload(seed)
    load.bulk_seed(USERS, RECORDS)
    victims = load.rng.sample(load.users, DELETIONS)
    operations, fault_end, service = FAULTS[name](load, victims, seed)
    rows = w.wait_terminal(operations, timeout=max(0.0, fault_end - now()) + DEADLINE)

    per_operation = []
    for operation in operations:
        mine = [r for r in rows if r["operation_id"] == operation]
        complete = all(r["status"] == "completed" for r in mine)
        finished = max(r["completed"] for r in mine) if complete else None
        per_operation.append({
            "completed": complete and finished <= fault_end + DEADLINE,
            "seconds": round(finished - mine[0]["created"], 3) if complete else None,
            "after_recovery": round(max(0.0, finished - fault_end), 3) if complete else None,
            "requests": sum(r["attempts"] for r in mine),
        })

    # The fault is over: whatever is down or unsent now gets a chance before inspection.
    for process in stack.PROCESSES:
        stack.control(process, "restore")
    for s in stack.DATABASES:
        stack.wait_for(lambda: stack.healthy(s), what=f"{s} health")
    state = verifier.snapshot()
    done = w.completed_users(rows)
    owners = load.inventory.owner_of()
    return {
        "mode": stack.MODE, "fault": name, "seed": seed, "service": service,
        "operations": per_operation,
        "residue_after_completion": len(verifier.residue(done, owners, state)),
        "rows_left_incomplete": len(verifier.residue(set(victims) - done, owners, state)),
        "collateral": len(verifier.collateral(load.inventory, set(load.users) - set(victims), state)),
    }


def main():
    seeds = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    chosen = sys.argv[2:] or list(FAULTS)
    results = []
    for seed in range(seeds):
        for name in chosen:
            try:
                row = trial(name, seed)
                ops = row["operations"]
                print(f"{row['mode']} seed={seed} {name}: {sum(o['completed'] for o in ops)}/{len(ops)} completed, "
                      f"residue_after_completion={row['residue_after_completion']} "
                      f"rows_left_incomplete={row['rows_left_incomplete']} collateral={row['collateral']}", flush=True)
            except Exception as error:
                row = {"mode": stack.MODE, "fault": name, "seed": seed, "error": repr(error)}
                print(row, flush=True)
            results.append(row)
            if not sys.argv[2:]:
                stack.save(f"rq2_{stack.MODE}", results)
    stack.reset()


if __name__ == "__main__":
    main()
