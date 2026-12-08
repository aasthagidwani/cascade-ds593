
import secrets
from uuid import uuid4
from urllib.error import HTTPError

from test_recovery import request, sql, wait_for

SHOP = "http://localhost:8000"
DELIVERY = "http://localhost:8001"
COORDINATOR = "http://localhost:8002"
MARKETING = "http://localhost:8003"

USER_ID = 1400000000 + secrets.randbelow(100000000)
ACTIVE_USER = USER_ID + 1
ORDER_ID = USER_ID


def expect_410(url, data):
    try:
        request("POST", url, data)
    except HTTPError as error:
        assert error.code == 410, (
            f"Expected 410, got {error.code}"
        )
        return

    raise AssertionError("Write was not rejected")


def replay(url, msg_type, payload):
    import json
    from urllib.request import Request, urlopen

    req = Request(
        url,
        data=json.dumps({
            "msg_type": msg_type,
            "payload": payload,
        }).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Msg-Id": str(uuid4()),
        },
    )

    with urlopen(req, timeout=10) as response:
        result = json.loads(response.read())
        assert response.status == 200
        assert result["status"] == "rejected", result


def main():
    print(f"Testing user {USER_ID}")

    for user_id in [USER_ID, ACTIVE_USER]:
        request("POST", f"{SHOP}/users", {
            "user_id": user_id,
            "name": "Guard Test User",
        })

    order = {
        "order_id": ORDER_ID,
        "user_id": USER_ID,
        "product": "Laptop",
        "address": "Test Street",
        "co_owner_ids": [],
    }

    request("POST", f"{SHOP}/orders", order)

    wait_for(lambda: sql(
        "delivery",
        f"SELECT COUNT(*) FROM shipments "
        f"WHERE user_id = {USER_ID}"
    ) == "1")

    wait_for(lambda: sql(
        "marketing",
        f"SELECT COUNT(*) FROM purchases "
        f"WHERE user_id = {USER_ID}"
    ) == "1")

    wait_for(lambda: sql(
        "marketing",
        f"SELECT COUNT(*) FROM delivery_events "
        f"WHERE user_id = {USER_ID}"
    ) == "1")

    print("PASS: Data reached all three services")

    operation = request(
        "DELETE",
        f"{COORDINATOR}/users/{USER_ID}",
    )

    operation_id = operation["operation_id"]

    wait_for(lambda: request(
        "GET",
        f"{COORDINATOR}/deletions/{operation_id}",
    )["status"] == "completed")

    print("PASS: Coordinated deletion completed")

    # Attempt to recreate the deleted user.
    expect_410(f"{SHOP}/users", {
        "user_id": USER_ID,
        "name": "Recreated User",
    })

    print("PASS: Deleted user cannot be recreated")

    # Attempt to create an order for a deleted user.
    expect_410(f"{SHOP}/orders", {
        **order,
        "order_id": ORDER_ID + 2,
    })

    print("PASS: Deleted user cannot create an order")

    # Attempt to add a deleted user as a co-owner.
    expect_410(f"{SHOP}/orders", {
        **order,
        "order_id": ORDER_ID + 3,
        "user_id": ACTIVE_USER,
        "co_owner_ids": [USER_ID],
    })

    print("PASS: Deleted co-owner rejected")

    shipment = {
        "shipment_id": ORDER_ID,
        "order_id": ORDER_ID,
        "user_id": USER_ID,
        "address": "Test Street",
        "co_owner_ids": [],
    }

    purchase = {
        "purchase_id": ORDER_ID,
        "order_id": ORDER_ID,
        "user_id": USER_ID,
        "product": "Laptop",
        "source": "shop",
        "co_owner_ids": [],
    }

    # Replay delayed messages with fresh message IDs.
    replay(
        f"{DELIVERY}/ingest",
        "shipment_created",
        shipment,
    )

    print("PASS: Delivery rejected delayed shipment")

    replay(
        f"{MARKETING}/ingest",
        "purchase_created",
        purchase,
    )

    print("PASS: Marketing rejected delayed purchase")

    replay(
        f"{MARKETING}/ingest",
        "shipment_created",
        shipment,
    )

    print("PASS: Marketing rejected delayed delivery event")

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
                f"WHERE user_id = {USER_ID}"
            )

            assert count == "0", (
                f"Data reappeared in {service}.{table}"
            )

        assert sql(
            service,
            f"SELECT status FROM user_state "
            f"WHERE user_id = {USER_ID}"
        ) == "deleted"

        print(f"PASS: {service} has no recreated records")

    assert sql(
        "shop",
        f"SELECT COUNT(*) FROM users "
        f"WHERE user_id = {ACTIVE_USER}"
    ) == "1"

    assert sql(
        "shop",
        f"SELECT COUNT(*) FROM orders "
        f"WHERE order_id IN ({ORDER_ID + 2}, {ORDER_ID + 3})"
    ) == "0"

    print("PASS: Active user preserved")
    print("PASS: Rejected orders were not created")
    print("\nPASS: All write guard tests passed")


if __name__ == "__main__":
    main()
