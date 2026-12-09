"""Audit probe for the reviewer's ID-collision claim (scratch only). Synthetic data."""
import httpx

from . import stack, workload as w


def post(service, path, body):
    return httpx.post(stack.url(service, path), json=body, timeout=10).status_code


def main():
    stack.reset()
    print("shipment 7 for user 1:", post("delivery", "/shipments",
          {"shipment_id": 7, "user_id": 1, "order_id": 7, "address": "CNRY1Z 1 Example St"}))
    post("shop", "/users", {"user_id": 2, "name": "CNRY2Z"})
    print("shop order 7 for user 2:", post("shop", "/orders",
          {"order_id": 7, "user_id": 2, "product": "p", "address": "CNRY2Z 2 Example St"}))
    stack.wait_drained()
    print("before delete: owners", stack.query("delivery", "SELECT user_id FROM shipment_owners ORDER BY 1"))
    op = w.request_deletion(1)
    rows = w.wait_terminal([op], 60)
    print("coordinator:", {r["service_name"]: r["status"] for r in rows})
    print("collision: delivery.shipments after deleting user 1:", stack.query("delivery", "SELECT * FROM shipments"))
    stack.reset()


if __name__ == "__main__":
    main()
