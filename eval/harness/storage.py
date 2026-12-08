"""RQ3: what stays behind after deletion?   python -m harness.storage

Seeds each size, deletes EVERY user through the coordinator, then measures what each database still
holds (rq3tomb_<mode>.json). Sizes are reported twice: as PostgreSQL left them (with dead rows) and
after VACUUM FULL (live rows only). The same seed gives the same rows, so one repetition per size.
"""
from . import stack, verifier
from . import workload as w
from .rq3 import CONFIGS


def measure() -> dict:
    return {
        f"{s}.{t}": stack.query(s, f"SELECT count(*) AS rows, pg_total_relation_size('{t}') AS bytes FROM {t}")[0]
        for s in stack.DATABASES for t in stack.tables(s)
    }


def compact():
    for service in stack.DATABASES:
        stack.query(service, "VACUUM FULL")


def unfinished() -> int:
    return stack.query("coordinator", "SELECT count(*) AS n FROM deletion_targets WHERE status <> 'completed'")[0]["n"]


def main():
    results = []
    for users, records in CONFIGS:
        stack.reset()
        load = w.Workload(0)
        load.bulk_seed(users, records)
        stack.control("shop-relay", "kill")
        stack.control("delivery-relay", "kill")
        compact()
        before = measure()
        for uid in load.users:
            w.request_deletion(uid)
        stack.wait_for(lambda: unfinished() == 0, timeout=7200, interval=5, what="every deletion to complete")
        as_left = measure()
        residue = len(verifier.residue(set(load.users), load.inventory.owner_of()))
        compact()
        row = {"mode": stack.MODE, "users": users, "records": records, "residue_rows": residue,
               "before": before, "as_left": as_left, "compacted": measure()}
        results.append(row)
        total = {k: sum(t["bytes"] for t in row[k].values()) for k in ("before", "as_left", "compacted")}
        print({"users": users, "records": records, "residue_rows": residue} | total, flush=True)
        stack.save(f"rq3tomb_{stack.MODE}", {"rows": results})
    stack.reset()


if __name__ == "__main__":
    main()
