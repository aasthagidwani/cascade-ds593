
import os
import secrets
import time

from test_recovery import request, sql, wait_for, compose

SHOP = "http://localhost:8000"
COORDINATOR = "http://localhost:8002"
DELIVERY = "http://localhost:8001"

NUM_USERS = 10

BASE_ID = 1600000000 + secrets.randbelow(10000000)
USER_IDS = list(range(BASE_ID, BASE_ID + NUM_USERS))


def main():
    project = os.environ.get("COMPOSE_PROJECT_NAME", "")

    if not project.startswith("cascade-guard-test-"):
        raise RuntimeError(
            "Run this only in the isolated test environment"
        )

    request("GET", f"{DELIVERY}/health")

    user_list = ",".join(map(str, USER_IDS))
    operations = {}

    print(f"Creating {NUM_USERS} test users", flush=True)

    for user_id in USER_IDS:
        request("POST", f"{SHOP}/users", {
            "user_id": user_id,
            "name": f"Backlog Test {user_id}",
        })

        request("POST", f"{SHOP}/orders", {
            "order_id": user_id,
            "user_id": user_id,
            "product": "Laptop",
            "address": "Test Street",
        })

    wait_for(lambda: sql(
        "delivery",
        f"SELECT COUNT(*) FROM shipments "
        f"WHERE user_id IN ({user_list})"
    ) == str(NUM_USERS))

    wait_for(lambda: sql(
        "marketing",
        f"SELECT COUNT(*) FROM delivery_events "
        f"WHERE user_id IN ({user_list})"
    ) == str(NUM_USERS))

    print("PASS: All users have downstream records")

    def get_status(operation_id):
        return request(
            "GET",
            f"{COORDINATOR}/deletions/{operation_id}",
        )

    def all_partial():
        for operation_id in operations.values():
            result = get_status(operation_id)

            target = next(
                service for service in result["services"]
                if service["service_name"] == "delivery"
            )

            if target["status"] != "partial":
                return False

            assert target["attempts"] == 5

        return True

    try:
        compose("stop", "delivery")

        for user_id in USER_IDS:
            operation = request(
                "DELETE",
                f"{COORDINATOR}/users/{user_id}",
            )

            operations[user_id] = operation["operation_id"]

        print(
            f"PASS: {NUM_USERS} deletion requests submitted",
            flush=True,
        )

        print("Waiting for backlog to reach partial status...")

        wait_for(all_partial, timeout=300)

        print("PASS: All Delivery targets reached partial")

        pending = request(
            "GET",
            f"{COORDINATOR}/services/delivery/pending",
        )

        pending_ids = {
            item["operation_id"] for item in pending
        }

        assert set(operations.values()).issubset(pending_ids)

        print("PASS: Pending endpoint includes entire backlog")

        assert sql(
            "delivery",
            f"SELECT COUNT(*) FROM shipments "
            f"WHERE user_id IN ({user_list})"
        ) == str(NUM_USERS)

        print("PASS: Shipments remain during outage")

        start = time.monotonic()

        compose("start", "delivery")

        print("Waiting for automatic backlog recovery...")

        wait_for(
            lambda: all(
                get_status(op)["status"] == "completed"
                for op in operations.values()
            ),
            timeout=300,
        )

        elapsed = time.monotonic() - start

        print("PASS: Entire backlog completed automatically")
        print(f"Observed recovery time: {elapsed:.2f} seconds")

        pending = request(
            "GET",
            f"{COORDINATOR}/services/delivery/pending",
        )

        assert not (
            set(operations.values())
            & {item["operation_id"] for item in pending}
        )

        print("PASS: Completed backlog removed from pending list")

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

        for service, names in tables.items():
            for table in names:
                count = sql(
                    service,
                    f"SELECT COUNT(*) FROM {table} "
                    f"WHERE user_id IN ({user_list})"
                )

                assert count == "0", (
                    f"Remaining records in {service}.{table}"
                )

            count = sql(
                service,
                f"SELECT COUNT(*) FROM user_state "
                f"WHERE user_id IN ({user_list}) "
                f"AND status = 'deleted'"
            )

            assert count == str(NUM_USERS)

            print(
                f"PASS: {service} cleanup and all tombstones"
            )

        print("\nPASS: All backlog recovery tests passed")

    finally:
        compose("start", "delivery")


if __name__ == "__main__":
    main()
