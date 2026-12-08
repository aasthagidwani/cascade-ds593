
import json
import os
import secrets
import subprocess
import time
from urllib.request import Request, urlopen

USER_ID = 1200000000 + secrets.randbelow(100000000)

SHOP = "http://localhost:8000"
DELIVERY = "http://localhost:8001"
COORDINATOR = "http://localhost:8002"


def request(method, url, data=None):
    body = json.dumps(data).encode() if data is not None else None

    req = Request(
        url,
        data=body,
        method=method,
        headers={"Content-Type": "application/json"},
    )

    with urlopen(req, timeout=10) as response:
        return json.loads(response.read())


def compose(*args):
    subprocess.run(
        ["docker", "compose", *args],
        check=True,
    )


def sql(service, query):
    return subprocess.check_output(
        [
            "docker", "compose", "exec", "-T",
            f"{service}-db",
            "psql", "-U", "cascade", "-d", service,
            "-v", "ON_ERROR_STOP=1",
            "-Atq", "-c", query,
        ],
        text=True,
    ).strip()


def wait_for(condition, timeout=120):
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(2)

    raise AssertionError("Timed out waiting for condition")


def main():
    project = os.environ.get("COMPOSE_PROJECT_NAME", "")

    if not project.startswith("cascade-guard-test-"):
        raise RuntimeError(
            "Run this only in the isolated test environment"
        )

    request("GET", f"{DELIVERY}/health")

    print(f"Testing user {USER_ID}", flush=True)

    request("POST", f"{SHOP}/users", {
        "user_id": USER_ID,
        "name": "Recovery Test",
    })

    request("POST", f"{SHOP}/orders", {
        "order_id": USER_ID,
        "user_id": USER_ID,
        "product": "Laptop",
        "address": "Test Street",
    })

    wait_for(lambda: sql(
        "delivery",
        f"SELECT COUNT(*) FROM shipments "
        f"WHERE user_id = {USER_ID}"
    ) == "1")

    wait_for(lambda: sql(
        "marketing",
        f"SELECT COUNT(*) FROM delivery_events "
        f"WHERE user_id = {USER_ID}"
    ) == "1")

    print("PASS: Data reached downstream services", flush=True)

    try:
        compose("stop", "delivery")

        operation = request(
            "DELETE",
            f"{COORDINATOR}/users/{USER_ID}",
        )

        operation_id = operation["operation_id"]

        def status():
            return request(
                "GET",
                f"{COORDINATOR}/deletions/{operation_id}",
            )

        def delivery_target():
            return next(
                target for target in status()["services"]
                if target["service_name"] == "delivery"
            )

        print("Waiting for partial status...", flush=True)

        wait_for(
            lambda: delivery_target()["status"] == "partial"
        )

        assert delivery_target()["attempts"] == 5

        print("PASS: Five failed attempts reached partial status")

        pending = request(
            "GET",
            f"{COORDINATOR}/services/delivery/pending",
        )

        assert any(
            item["operation_id"] == operation_id
            and item["user_id"] == USER_ID
            for item in pending
        )

        print("PASS: Pending endpoint includes partial deletion")

        assert sql(
            "delivery",
            f"SELECT COUNT(*) FROM shipments "
            f"WHERE user_id = {USER_ID}"
        ) == "1"

        print("PASS: Shipment remains while Delivery is offline")

        compose("start", "delivery")

        print("Waiting for automatic recovery...", flush=True)

        wait_for(lambda: status()["status"] == "completed")

        assert delivery_target()["attempts"] >= 6

        print("PASS: Automatic recovery completed")

        pending = request(
            "GET",
            f"{COORDINATOR}/services/delivery/pending",
        )

        assert not any(
            item["operation_id"] == operation_id
            for item in pending
        )

        print("PASS: Completed deletion excluded from pending list")

        tables = {
            "shop": ["users", "orders", "order_owners"],
            "delivery": ["shipments", "shipment_owners"],
            "marketing": [
                "purchases",
                "purchase_owners",
                "delivery_events",
                "delivery_event_owners",
                "profiles",
            ],
        }

        for service, table_names in tables.items():
            for table in table_names:
                count = sql(
                    service,
                    f"SELECT COUNT(*) FROM {table} "
                    f"WHERE user_id = {USER_ID}"
                )

                assert count == "0", (
                    f"Remaining records in {service}.{table}"
                )

            tombstone = sql(
                service,
                f"SELECT status FROM user_state "
                f"WHERE user_id = {USER_ID}"
            )

            assert tombstone == "deleted"

            print(f"PASS: {service} cleanup and tombstone")

        print("\nPASS: All automatic recovery tests passed")

    finally:
        compose("start", "delivery")


if __name__ == "__main__":
    main()
