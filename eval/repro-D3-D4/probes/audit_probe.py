"""Audit probes (scratch only, never committed). Synthetic data."""
import threading
import time

import httpx

from . import stack

KEY = 515151


def code(method, service, path, **kw):
    try:
        return httpx.request(method, stack.url(service, path), timeout=15, **kw).status_code
    except httpx.HTTPError as error:
        return type(error).__name__


def poison_catch_up():
    """A deletion that always fails locally is pending when shop restarts."""
    stack.reset()
    code("POST", "shop", "/users", json={"user_id": 1, "name": "synthetic"})
    code("POST", "shop", "/orders", json={"order_id": 1, "user_id": 1, "product": "p", "address": "a",
                                          "co_owner_ids": [2]})
    op = httpx.delete(stack.url("coordinator", "/users/1")).json()["operation_id"]
    time.sleep(2)
    stack.control("shop", "kill", down=1)
    for waited in (15, 45, 90):
        time.sleep(waited - (0 if waited == 15 else {45: 15, 90: 45}[waited]))
        health = code("GET", "shop", "/health")
        other = code("POST", "shop", "/users", json={"user_id": 100 + waited, "name": "unrelated"})
        print(f"poison: t+{waited}s shop /health={health} unrelated POST /users={other}")
    state = httpx.get(stack.url("coordinator", f"/deletions/{op}")).json()
    print("poison: coordinator", state["status"],
          [(s["service_name"], s["status"], s["attempts"]) for s in state["services"]])


def co_owner_race(service, create_path, body, table, owner_table, key):
    """Delete both owners of one record at the same time; hold both just before commit."""
    stack.reset()
    print(f"race {service}: create={code('POST', service, create_path, json=body)}")
    with stack.db(service) as conn:
        conn.execute(f"""CREATE OR REPLACE FUNCTION eval_pause() RETURNS trigger LANGUAGE plpgsql AS $$
                         BEGIN IF NEW.status = 'deleted' THEN PERFORM pg_advisory_xact_lock_shared({KEY});
                         END IF; RETURN NEW; END $$""")
        conn.execute("CREATE TRIGGER eval_pause BEFORE UPDATE ON user_state "
                     "FOR EACH ROW EXECUTE FUNCTION eval_pause()")
    answers = {}
    with stack.db(service) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (KEY,))
        threads = [threading.Thread(target=lambda u=u: answers.__setitem__(u, code("DELETE", service, f"/users/{u}")))
                   for u in (1, 2)]
        for t in threads:
            t.start()
        try:
            stack.wait_for(lambda: stack.query(
                service, "SELECT count(*) AS n FROM pg_locks WHERE locktype='advisory' AND NOT granted")[0]["n"] == 2,
                8, what="both deletes paused")
            print(f"race {service}: both deletes reached commit point concurrently")
        except TimeoutError as error:
            print(f"race {service}: {error}")
        holder.execute("SELECT pg_advisory_unlock(%s)", (KEY,))
        for t in threads:
            t.join()
    rows = stack.query(service, f"SELECT * FROM {table}")
    owners = stack.query(service, f"SELECT * FROM {owner_table}")
    print(f"race {service}: answers={answers} {table}={rows} {owner_table}={owners}")


def main():
    co_owner_race("delivery", "/shipments",
                  {"shipment_id": 1, "user_id": 1, "order_id": 1, "address": "SYNTH 1 Example St",
                   "co_owner_ids": [2]}, "shipments", "shipment_owners", "shipment_id")
    co_owner_race("marketing", "/purchases",
                  {"purchase_id": 1, "user_id": 1, "order_id": 1, "product": "SYNTH item", "source": "api",
                   "co_owner_ids": [2]}, "purchases", "purchase_owners", "purchase_id")
    poison_catch_up()
    stack.reset()


if __name__ == "__main__":
    main()
