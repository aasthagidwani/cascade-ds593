import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("shop.catchup")

DATABASE_URL = os.environ["DATABASE_URL"]
# Cascade evaluation overlay. Guards need READ COMMITTED (psycopg/PostgreSQL default).
GUARDS = os.environ.get("CASCADE_GUARDS") == "1"

# Startup catch-up: until READY, every endpoint (including /health) answers 503.
COORDINATOR_URL = os.environ.get("COORDINATOR_URL", "http://coordinator:8000").rstrip("/")
SERVICE_NAME = "shop"
CATCH_UP_MAX_DELAY = 30
READY = False
CATCH_UP_TASK = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global CATCH_UP_TASK
    # Start catch-up in the background and return at once; never awaited here.
    CATCH_UP_TASK = asyncio.create_task(asyncio.to_thread(catch_up_worker))
    yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def readiness_gate(request, call_next):
    if not READY:
        return JSONResponse(status_code=503, content={"status": "catching_up"})
    return await call_next(request)


def lock_owners(cursor, owner_ids):
    """Writer guard: share-lock every owner's user_state row (created if missing) in
    ascending order until commit. True only if all owners are active."""
    ids = sorted({owner for owner in owner_ids if owner is not None})
    for owner_id in ids:
        cursor.execute(
            "INSERT INTO user_state (user_id, status) VALUES (%s, 'active') ON CONFLICT (user_id) DO NOTHING",
            (owner_id,),
        )
    if not ids:
        return True
    cursor.execute(
        "SELECT status FROM user_state WHERE user_id = ANY(%s) ORDER BY user_id FOR SHARE",
        (ids,),
    )
    return all(row[0] == "active" for row in cursor.fetchall())


def lock_for_delete(cursor, user_id):
    """Deleter guard: exclusive lock on the user's row; waits for in-flight writers."""
    cursor.execute(
        "INSERT INTO user_state (user_id, status) VALUES (%s, 'active') ON CONFLICT (user_id) DO NOTHING",
        (user_id,),
    )
    cursor.execute("SELECT 1 FROM user_state WHERE user_id = %s FOR UPDATE", (user_id,))


def scrub_outbox(cursor, user_id):
    """Remove the user from outbox rows in any status: delete single-owner rows, strip the
    user from owner_ids and payload of shared ones."""
    cursor.execute(
        """
        SELECT msg_id, owner_ids, payload FROM outbox
        WHERE %s = ANY(owner_ids) OR payload->>'user_id' = %s
           OR payload->'co_owner_ids' @> %s::jsonb
        ORDER BY msg_id FOR UPDATE
        """,
        (user_id, str(user_id), json.dumps([user_id])),
    )
    for msg_id, owners, payload in cursor.fetchall():
        remaining = [owner for owner in owners if owner != user_id]
        if not remaining:
            cursor.execute("DELETE FROM outbox WHERE msg_id = %s", (msg_id,))
            continue
        if payload.get("user_id") == user_id:
            payload["user_id"] = min(remaining)
        payload["co_owner_ids"] = [
            owner for owner in payload.get("co_owner_ids", [])
            if owner != user_id and owner != payload.get("user_id")
        ]
        cursor.execute(
            "UPDATE outbox SET owner_ids = %s, payload = %s WHERE msg_id = %s",
            (remaining, json.dumps(payload), msg_id),
        )


@app.get("/health")
def health():
    try:
        with psycopg.connect(
            DATABASE_URL,
            connect_timeout=3,
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
    except psycopg.OperationalError:
        raise HTTPException(
            status_code=503,
            detail="Shop database is unavailable",
        )

    return {"service": "shop", "status": "running"}


@app.get("/users")
def get_users():
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT user_id, name FROM users ORDER BY user_id"
            )
            users = cursor.fetchall()

    return {"users": users}


@app.get("/users/{user_id}/state")
def get_user_state(user_id: int):
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT user_id, status, created_at, tombstoned_at
                FROM user_state
                WHERE user_id = %s
                """,
                (user_id,),
            )
            user_state = cursor.fetchone()

    if user_state is None:
        raise HTTPException(
            status_code=404,
            detail="User state not found",
        )

    return user_state


@app.delete("/users/{user_id}")
def delete_user(user_id: int):
    with psycopg.connect(DATABASE_URL) as connection:
        with connection.cursor() as cursor:
            if GUARDS:
                lock_for_delete(cursor, user_id)
            cursor.execute(
                "SELECT order_id FROM order_owners WHERE user_id = %s ORDER BY order_id",
                (user_id,),
            )
            owned_orders = [row[0] for row in cursor.fetchall()]

            for order_id in owned_orders:
                # The order passes to the lowest-id other owner that is a shop user
                # (orders.user_id references users). Owner rows for ids with no shop user
                # can exist from before unknown co-owners were rejected.
                cursor.execute(
                    """
                    SELECT oo.user_id
                    FROM order_owners oo
                    JOIN users u ON u.user_id = oo.user_id
                    WHERE oo.order_id = %s AND oo.user_id != %s
                    ORDER BY oo.user_id
                    LIMIT 1
                    """,
                    (order_id, user_id),
                )
                replacement_owner = cursor.fetchone()
                if replacement_owner is not None:
                    cursor.execute(
                        "UPDATE orders SET user_id = %s WHERE order_id = %s AND user_id = %s",
                        (replacement_owner[0], order_id, user_id),
                    )
                else:
                    # No other owner is a shop user: drop the owner rows of nonexistent
                    # users so the order is orphaned and deleted below.
                    cursor.execute(
                        """
                        DELETE FROM order_owners oo
                        WHERE oo.order_id = %s AND oo.user_id != %s
                          AND NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id = oo.user_id)
                        """,
                        (order_id, user_id),
                    )

            cursor.execute(
                "DELETE FROM order_owners WHERE user_id = %s",
                (user_id,),
            )

            cursor.execute(
                """
                SELECT order_id
                FROM orders o
                WHERE NOT EXISTS (
                    SELECT 1 FROM order_owners oo WHERE oo.order_id = o.order_id
                )
                """
            )
            orphaned_orders = [row[0] for row in cursor.fetchall()]

            cursor.execute(
                """
                DELETE FROM orders o
                WHERE NOT EXISTS (
                    SELECT 1 FROM order_owners oo WHERE oo.order_id = o.order_id
                )
                """
            )
            orders_deleted = cursor.rowcount

            cursor.execute(
                "DELETE FROM users WHERE user_id = %s",
                (user_id,),
            )
            users_deleted = cursor.rowcount

            scrub_outbox(cursor, user_id)

            cursor.execute(
                """
                INSERT INTO user_state (user_id, status, tombstoned_at)
                VALUES (%s, 'deleted', now())
                ON CONFLICT (user_id)
                DO UPDATE SET status = 'deleted', tombstoned_at = now()
                """,
                (user_id,),
            )

    return {
        "user_id": user_id,
        "users_deleted": users_deleted,
        "orders_deleted": orders_deleted,
    }


class NewUser(BaseModel):
    user_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=100)


@app.post("/users", status_code=201)
def create_user(user: NewUser):
    try:
        with psycopg.connect(DATABASE_URL) as connection:
            with connection.cursor() as cursor:
                if GUARDS and not lock_owners(cursor, [user.user_id]):
                    raise HTTPException(status_code=410, detail="User is deleted")
                cursor.execute(
                    "INSERT INTO users (user_id, name) VALUES (%s, %s)",
                    (user.user_id, user.name),
                )
                cursor.execute(
                    """
                    INSERT INTO user_state (user_id, status)
                    VALUES (%s, 'active')
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (user.user_id,),
                )
    except psycopg.errors.UniqueViolation:
        raise HTTPException(
            status_code=409,
            detail="A user with this ID already exists",
        )
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Database error: {exc}",
        )

    return {"user_id": user.user_id, "name": user.name}


class NewOrder(BaseModel):
    order_id: int = Field(gt=0)
    user_id: int = Field(gt=0)
    product: str = Field(min_length=1, max_length=100)
    address: str | None = Field(default=None, min_length=1, max_length=300)
    co_owner_ids: list[int] = Field(default_factory=list)


@app.post("/orders", status_code=201)
def create_order(order: NewOrder):
    owner_ids = list(dict.fromkeys([order.user_id, *order.co_owner_ids]))
    msg_id = uuid4()
    shipment_payload = {
        "shipment_id": order.order_id,
        "user_id": order.user_id,
        "order_id": order.order_id,
        "address": order.address,
        "co_owner_ids": order.co_owner_ids,
    }
    marketing_payload = {
        "purchase_id": order.order_id,
        "user_id": order.user_id,
        "order_id": order.order_id,
        "product": order.product,
        "source": "shop",
        "co_owner_ids": order.co_owner_ids,
    }

    try:
        with psycopg.connect(DATABASE_URL) as connection:
            with connection.cursor() as cursor:
                if GUARDS and not lock_owners(cursor, owner_ids):
                    raise HTTPException(status_code=410, detail="An owner is deleted")
                # Every co-owner must be a shop user. Checked after the guard (a deleted
                # co-owner stays 410), whose share locks keep these users from being
                # deleted before commit. Raising rolls back the guard's user_state rows.
                co_owner_ids = [owner for owner in owner_ids if owner != order.user_id]
                if co_owner_ids:
                    cursor.execute(
                        "SELECT user_id FROM users WHERE user_id = ANY(%s)",
                        (co_owner_ids,),
                    )
                    known = {row[0] for row in cursor.fetchall()}
                    missing = [owner for owner in co_owner_ids if owner not in known]
                    if missing:
                        raise HTTPException(
                            status_code=404,
                            detail=f"Co-owner does not exist: {missing}",
                        )
                cursor.execute(
                    """
                    INSERT INTO orders (order_id, user_id, product, address)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (order.order_id, order.user_id, order.product, order.address),
                )

                for owner_id in owner_ids:
                    cursor.execute(
                        """
                        INSERT INTO order_owners (order_id, user_id)
                        VALUES (%s, %s)
                        ON CONFLICT (order_id, user_id) DO NOTHING
                        """,
                        (order.order_id, owner_id),
                    )

                    cursor.execute(
                        """
                        INSERT INTO user_state (user_id, status)
                        VALUES (%s, 'active')
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (owner_id,),
                    )

                cursor.execute(
                    """
                    INSERT INTO outbox (
                        msg_id, dest_service, msg_type, owner_ids, payload, status,
                        attempts, next_attempt_at, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, 'pending', 0, now(), now())
                    """,
                    (
                        msg_id,
                        "delivery",
                        "shipment_created",
                        owner_ids,
                        json.dumps(shipment_payload),
                    ),
                )
                cursor.execute(
                    """
                    INSERT INTO outbox (
                        msg_id, dest_service, msg_type, owner_ids, payload, status,
                        attempts, next_attempt_at, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, 'pending', 0, now(), now())
                    """,
                    (
                        uuid4(),
                        "marketing",
                        "purchase_created",
                        owner_ids,
                        json.dumps(marketing_payload),
                    ),
                )
    except psycopg.errors.UniqueViolation:
        raise HTTPException(
            status_code=409,
            detail="An order with this ID already exists",
        )
    except psycopg.errors.ForeignKeyViolation:
        raise HTTPException(
            status_code=404,
            detail="This user does not exist",
        )
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Database error: {exc}",
        )

    return {
        "order_id": order.order_id,
        "user_id": order.user_id,
        "product": order.product,
        "address": order.address,
        "co_owner_ids": order.co_owner_ids,
    }


@app.get("/orders/{order_id}")
def get_order(order_id: int):
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT order_id, user_id, product FROM orders WHERE order_id = %s",
                (order_id,),
            )
            order = cursor.fetchone()

            if order is None:
                raise HTTPException(
                    status_code=404,
                    detail="Order not found",
                )

            cursor.execute(
                "SELECT user_id FROM order_owners WHERE order_id = %s ORDER BY user_id",
                (order_id,),
            )
            owners = [row["user_id"] for row in cursor.fetchall()]

    order["owners"] = owners
    return order


@app.get("/orders")
def get_orders():
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT order_id, user_id, product FROM orders ORDER BY order_id"
            )
            orders = cursor.fetchall()

    for order in orders:
        with psycopg.connect(
            DATABASE_URL,
            row_factory=dict_row,
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT user_id FROM order_owners WHERE order_id = %s ORDER BY user_id",
                    (order["order_id"],),
                )
                order["owners"] = [row["user_id"] for row in cursor.fetchall()]

    return {"orders": orders}


def fetch_pending(client):
    """GET this service's pending/partial deletions from the coordinator, retrying
    with capped backoff until it answers."""
    url = f"{COORDINATOR_URL}/services/{SERVICE_NAME}/pending"
    delay = 1
    while True:
        try:
            response = client.get(url)
            response.raise_for_status()
            return response.json()
        except Exception as exc:
            logger.warning(
                "catch-up: coordinator unreachable url=%s error=%r; retrying in %ss",
                url, exc, delay,
            )
            time.sleep(delay)
            delay = min(delay * 2, CATCH_UP_MAX_DELAY)


def catch_up_delete(user_id, operation_id):
    """Run the local delete (same function as DELETE /users/{id}) until it succeeds."""
    delay = 1
    while True:
        try:
            delete_user(user_id)
            return
        except Exception as exc:
            logger.warning(
                "catch-up: delete failed user_id=%s operation_id=%s error=%r; retrying in %ss",
                user_id, operation_id, exc, delay,
            )
            time.sleep(delay)
            delay = min(delay * 2, CATCH_UP_MAX_DELAY)


def catch_up_worker():
    """Apply deletions this service missed while it was down, then mark it ready.
    Does not wait for the coordinator to mark anything completed: the coordinator
    retries this service itself once /health returns 200."""
    global READY
    processed_ids = set()
    processed_users = set()

    def process(items):
        for item in items:
            operation_id = str(item["operation_id"])
            if operation_id in processed_ids:
                continue
            user_id = int(item["user_id"])
            catch_up_delete(user_id, operation_id)
            processed_ids.add(operation_id)
            processed_users.add(user_id)

    logger.info("catch-up: starting, coordinator=%s", COORDINATOR_URL)
    while True:
        try:
            with httpx.Client(timeout=5.0) as client:
                process(fetch_pending(client))
                # One more pass picks up deletions created during the first pass.
                process(fetch_pending(client))
            break
        except Exception:
            logger.exception("catch-up: unexpected error; restarting pass in 5s")
            time.sleep(5)

    READY = True
    logger.info("catch-up complete: %s users", len(processed_users))
