"""Seeded synthetic workload plus an independent inventory of the records and copies it expects.

Every personal value carries a canary "CNRY<user>Z", so the verifier can find copies anywhere.
Records are single-owner (proposal scope: shared records are out of scope).
"""
import itertools
import json
import random
import uuid

import httpx

from . import stack


def name(uid):
    return f"CNRY{uid}Z Test User"


def product(uid, oid):
    return f"CNRY{uid}Z item {oid}"


def address(uid, oid):
    return f"CNRY{uid}Z {oid} Example St"


class Inventory:
    """expected[(service, table, id)] = (owner, {column: value})."""

    def __init__(self):
        self.expected = {}

    def user(self, uid):
        self.expected["shop", "users", uid] = (uid, {"name": name(uid)})

    def shipment(self, uid, sid):
        self.expected["delivery", "shipments", sid] = (uid, {"address": address(uid, sid)})

    def purchase(self, uid, pid):
        self.expected["marketing", "purchases", pid] = (uid, {"product": product(uid, pid)})

    def order(self, uid, oid):
        """A shop order and the copies forwarding must create."""
        self.expected["shop", "orders", oid] = (uid, {"product": product(uid, oid), "address": address(uid, oid)})
        self.shipment(uid, oid)
        self.purchase(uid, oid)
        self.expected["marketing", "delivery_events", oid] = (uid, {"address": address(uid, oid)})

    def owner_of(self):
        return {key[2]: owner for key, (owner, _) in self.expected.items() if key[1] != "users"}


class Workload:
    def __init__(self, seed: int = 0):
        self.rng = random.Random(seed)
        self.inventory = Inventory()
        self.ids = itertools.count(1000)
        self.users: list[int] = []

    # --- through the public API -------------------------------------------------------------

    def create_user(self, uid):
        stack.http.post(stack.url("shop", "/users"), json={"user_id": uid, "name": name(uid)}).raise_for_status()
        self.users.append(uid)
        self.inventory.user(uid)

    def create_order(self, uid) -> int:
        """Return the HTTP status; accepted orders are added to the inventory."""
        oid = next(self.ids)
        try:
            status = stack.http.post(stack.url("shop", "/orders"), json={
                "order_id": oid, "user_id": uid, "product": product(uid, oid), "address": address(uid, oid),
            }).status_code
        except httpx.HTTPError:
            return 0
        if status == 201:
            self.inventory.order(uid, oid)
        return status

    def create_shipment(self, uid) -> int:
        sid = next(self.ids)
        try:
            status = stack.http.post(stack.url("delivery", "/shipments"), json={
                "shipment_id": sid, "user_id": uid, "order_id": sid, "address": address(uid, sid),
            }).status_code
        except httpx.HTTPError:
            return 0
        if status == 201:
            self.inventory.shipment(uid, sid)
        return status

    def create_purchase(self, uid) -> int:
        pid = next(self.ids)
        try:
            status = stack.http.post(stack.url("marketing", "/purchases"), json={
                "purchase_id": pid, "user_id": uid, "order_id": pid, "product": product(uid, pid), "source": "api",
            }).status_code
        except httpx.HTTPError:
            return 0
        if status == 201:
            self.inventory.purchase(uid, pid)
        return status

    def populate(self, n_users: int, per_user: int):
        for uid in range(1, n_users + 1):
            self.create_user(uid)
            for _ in range(per_user):
                assert self.create_order(uid) == 201
        stack.wait_drained()

    # --- direct bulk load ------------------------------------------------------------------

    def bulk_seed(self, n_users: int, per_user: int):
        """Load the state that exists after forwarding, without waiting for the relays."""
        users = list(range(1, n_users + 1))
        orders = [(uid, next(self.ids)) for uid in users for _ in range(per_user)]
        self.users.extend(users)
        for uid in users:
            self.inventory.user(uid)
        for uid, oid in orders:
            self.inventory.order(uid, oid)
        states = [(u, "active") for u in users]

        def msg():
            return str(uuid.UUID(int=self.rng.getrandbits(128), version=4))

        def load(service, rows_by_table):
            with stack.db(service, autocommit=False) as conn:
                for table, columns, rows in rows_by_table:
                    with conn.cursor().copy(f"COPY {table} ({columns}) FROM STDIN") as copy:
                        for row in rows:
                            copy.write_row(row)
            stack.query(service, "ANALYZE")

        # One id per hop, shared by the sender's outbox and the receiver's dedupe and lineage rows,
        # so that redelivering a bulk-loaded message really is a duplicate.
        to_delivery = {oid: msg() for _, oid in orders}
        to_marketing = {oid: msg() for _, oid in orders}
        event = {oid: msg() for _, oid in orders}

        shop_msgs = []
        for uid, oid in orders:
            base = {"user_id": uid, "order_id": oid, "co_owner_ids": []}
            shop_msgs.append((to_delivery[oid], "delivery", "shipment_created", [uid],
                              json.dumps(base | {"shipment_id": oid, "address": address(uid, oid)}), "sent"))
            shop_msgs.append((to_marketing[oid], "marketing", "purchase_created", [uid],
                              json.dumps(base | {"purchase_id": oid, "product": product(uid, oid), "source": "shop"}),
                              "sent"))
        load("shop", [
            ("users", "user_id, name", [(u, name(u)) for u in users]),
            ("user_state", "user_id, status", states),
            ("orders", "order_id, user_id, product, address",
             [(o, u, product(u, o), address(u, o)) for u, o in orders]),
            ("order_owners", "order_id, user_id", [(o, u) for u, o in orders]),
            ("outbox", "msg_id, dest_service, msg_type, owner_ids, payload, status", shop_msgs),
        ])

        delivery_msgs, delivery_lineage = [], []
        for uid, oid in orders:
            payload = {"shipment_id": oid, "user_id": uid, "order_id": oid,
                       "address": address(uid, oid), "co_owner_ids": []}
            delivery_msgs.append((event[oid], "marketing", "shipment_created", json.dumps([uid]),
                                  json.dumps(payload), "sent"))
            delivery_lineage.append(("shipments", oid, "shop", "orders", oid, to_delivery[oid]))
        lineage_columns = "local_table, local_id, source_service, source_table, source_id, msg_id"
        load("delivery", [
            ("user_state", "user_id, status", states),
            ("shipments", "shipment_id, user_id, order_id, address", [(o, u, o, address(u, o)) for u, o in orders]),
            ("shipment_owners", "shipment_id, user_id", [(o, u) for u, o in orders]),
            ("lineage", lineage_columns, delivery_lineage),
            ("processed_messages", "msg_id", [(row[5],) for row in delivery_lineage]),
            ("outbox", "msg_id, dest_service, msg_type, owner_ids, payload, status", delivery_msgs),
        ])

        marketing_lineage = [("purchases", o, "shop", "orders", o, to_marketing[o]) for _, o in orders]
        marketing_lineage += [("delivery_events", o, "delivery", "shipments", o, event[o]) for _, o in orders]
        last = {u: o for u, o in orders}  # order ids increase, so the last write is the newest
        load("marketing", [
            ("user_state", "user_id, status", states),
            ("purchases", "purchase_id, user_id, order_id, product, source",
             [(o, u, o, product(u, o), "shop") for u, o in orders]),
            ("purchase_owners", "purchase_id, user_id", [(o, u) for u, o in orders]),
            ("profiles", "user_id, purchase_count, last_product",
             [(u, per_user, product(u, last[u])) for u in users if u in last]),
            ("delivery_events", "event_id, shipment_id, user_id, order_id, address",
             [(o, o, u, o, address(u, o)) for u, o in orders]),
            ("delivery_event_owners", "event_id, user_id", [(o, u) for u, o in orders]),
            ("lineage", lineage_columns, marketing_lineage),
            ("processed_messages", "msg_id", [(row[5],) for row in marketing_lineage]),
        ])


# --- deletion through the coordinator -------------------------------------------------------

def request_deletion(uid) -> str:
    response = stack.http.delete(stack.url("coordinator", f"/users/{uid}"))
    response.raise_for_status()
    return response.json()["operation_id"]


def targets(operations: list[str]) -> list[dict]:
    return stack.query("coordinator", """
        SELECT t.operation_id::text, k.user_id, t.service_name, t.status, t.attempts,
               extract(epoch FROM k.created_at)::float8 AS created,
               extract(epoch FROM t.completed_at)::float8 AS completed
        FROM deletion_targets t JOIN deletion_tasks k USING (operation_id)
        WHERE t.operation_id = ANY(%s::uuid[])""", (operations,))


def wait_terminal(operations: list[str], timeout: float = 120.0) -> list[dict]:
    """Wait until no target will change again, or time runs out.

    Nothing retries 'partial', except the worker of the application measured as mode "final".
    """
    waiting = {"pending", "partial"} if stack.MODE == "final" else {"pending"}
    try:
        stack.wait_for(lambda: all(t["status"] not in waiting for t in targets(operations)), timeout, 0.5)
    except TimeoutError:
        pass
    return targets(operations)


def completed_users(rows: list[dict]) -> set[int]:
    """Users whose deletion the coordinator reports as complete."""
    incomplete = {r["user_id"] for r in rows if r["status"] != "completed"}
    return {r["user_id"] for r in rows} - incomplete
