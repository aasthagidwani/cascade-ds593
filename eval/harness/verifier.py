"""Independent verifier: reads every table of every database directly; never asks a service.

residue()      rows still holding data of users who should be gone (covers queued payloads)
collateral()   expected records of other users that are missing or changed
stale writes   inserts made while a committed tombstone existed (audit triggers)
"""
import json
import re

from . import stack

CANARY = re.compile(r"CNRY(\d+)Z")
# Tombstones and operation metadata the proposal keeps. Only personal text counts against them.
METADATA = {"user_state", "processed_messages", "deletion_tasks", "deletion_targets"}
PRIMARY_KEY = {"users": "user_id", "orders": "order_id", "shipments": "shipment_id",
               "purchases": "purchase_id", "delivery_events": "event_id", "profiles": "user_id"}
AUDITED = {
    "shop": ("users", "orders", "order_owners"),
    "delivery": ("shipments", "shipment_owners"),
    "marketing": ("purchases", "purchase_owners", "profiles", "delivery_events", "delivery_event_owners"),
}


def snapshot() -> dict:
    return {
        (service, table): stack.query(service, f"SELECT * FROM {table}")
        for service in stack.DATABASES
        for table in stack.tables(service)
        if not table.startswith("eval_")
    }


def users_in(table: str, row: dict, record_owner: dict) -> set[int]:
    found = {int(u) for u in CANARY.findall(json.dumps(row, default=str))}
    if table in METADATA:
        return found
    payload = row.get("payload") or {}
    candidates = [row.get("user_id"), payload.get("user_id"),
                  *(row.get("owner_ids") or []), *(payload.get("co_owner_ids") or [])]
    if table == "lineage":
        candidates.append(record_owner.get(row["local_id"]))
    return found | {c for c in candidates if c is not None}


def residue(deleted: set[int], record_owner: dict | None = None, state: dict | None = None) -> list[dict]:
    state = snapshot() if state is None else state
    return [
        {"service": service, "table": table, "user_id": uid}
        for (service, table), rows in state.items()
        for row in rows
        for uid in sorted(users_in(table, row, record_owner or {}) & deleted)
    ]


def collateral(inventory, survivors: set[int], state: dict | None = None) -> list[str]:
    state = snapshot() if state is None else state
    index = {
        (service, table): {row[PRIMARY_KEY[table]]: row for row in rows}
        for (service, table), rows in state.items() if table in PRIMARY_KEY
    }
    problems = []

    def check(key, columns):
        service, table, record = key
        row = index[service, table].get(record)
        if row is None:
            problems.append(f"missing {service}.{table} {record}")
        elif any(row[c] != v for c, v in columns.items()):
            problems.append(f"changed {service}.{table} {record}")

    purchases: dict[int, list] = {}
    for key, (owner, columns) in list(inventory.expected.items()):
        if owner not in survivors:
            continue
        check(key, columns)
        if key[1] == "purchases":
            purchases.setdefault(owner, []).append((key[2], columns["product"]))
    for owner, items in purchases.items():  # derived profile
        check(("marketing", "profiles", owner), {"purchase_count": len(items), "last_product": max(items)[1]})
    return problems


def install_audit():
    for service, names in AUDITED.items():
        with stack.db(service) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS eval_stale (tbl text, user_id int)")
            conn.execute("""
                CREATE OR REPLACE FUNCTION eval_audit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF EXISTS (SELECT 1 FROM user_state WHERE user_id = NEW.user_id AND status = 'deleted') THEN
                        INSERT INTO eval_stale VALUES (TG_TABLE_NAME, NEW.user_id);
                    END IF;
                    RETURN NULL;
                END $$""")
            for table in names:
                conn.execute(f"CREATE OR REPLACE TRIGGER eval_audit AFTER INSERT ON {table} "
                             "FOR EACH ROW EXECUTE FUNCTION eval_audit()")


def stale_writes() -> list[dict]:
    return [{"service": s} | row for s in AUDITED for row in stack.query(s, "SELECT * FROM eval_stale")]
