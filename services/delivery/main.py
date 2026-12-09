import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import httpx
import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("delivery.catchup")

DATABASE_URL = os.environ["DATABASE_URL"]
# Cascade evaluation overlay. Guards need READ COMMITTED (psycopg/PostgreSQL default).
GUARDS = os.environ.get("CASCADE_GUARDS") == "1"

# Startup catch-up: until READY, every endpoint (including /health) answers 503.
COORDINATOR_URL = os.environ.get("COORDINATOR_URL", "http://coordinator:8000").rstrip("/")
SERVICE_NAME = "delivery"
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
        WHERE owner_ids @> %s::jsonb OR payload->>'user_id' = %s
           OR payload->'co_owner_ids' @> %s::jsonb
        ORDER BY msg_id FOR UPDATE
        """,
        (json.dumps([user_id]), str(user_id), json.dumps([user_id])),
    )
    for msg_id, owners, payload in cursor.fetchall():
        remaining = [owner for owner in owners or [] if owner is not None and owner != user_id]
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
            (json.dumps(remaining), json.dumps(payload), msg_id),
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
            detail="Delivery database is unavailable",
        )

    return {"service": "delivery", "status": "running"}


class NewShipment(BaseModel):
    shipment_id: int = Field(gt=0)
    user_id: int = Field(gt=0)
    order_id: int = Field(gt=0)
    address: str | None = Field(default=None, min_length=1, max_length=300)
    co_owner_ids: list[int] = Field(default_factory=list)


class IngestMessage(BaseModel):
    msg_type: str = Field(min_length=1)
    payload: dict


@app.post("/ingest")
def ingest_message(msg: IngestMessage, request: Request):
    msg_id = request.headers.get("X-Msg-Id")
    if msg_id is None:
        raise HTTPException(
            status_code=400,
            detail="X-Msg-Id header is required",
        )

    try:
        UUID(msg_id)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="X-Msg-Id must be a UUID",
        )

    payload = msg.payload or {}
    shipment = payload
    owner_ids = list(dict.fromkeys([shipment.get("user_id"), *shipment.get("co_owner_ids", [])]))

    try:
        with psycopg.connect(DATABASE_URL) as connection:
            with connection.cursor() as cursor:
                allowed = not GUARDS or lock_owners(cursor, owner_ids)
                cursor.execute(
                    """
                    INSERT INTO processed_messages (msg_id)
                    VALUES (%s)
                    ON CONFLICT (msg_id) DO NOTHING
                    """,
                    (msg_id,),
                )
                if cursor.rowcount == 0:
                    return {"status": "duplicate", "msg_id": msg_id}
                if not allowed:
                    return {"status": "rejected", "msg_id": msg_id}

                cursor.execute(
                    """
                    INSERT INTO shipments
                        (shipment_id, user_id, order_id, address)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (shipment_id) DO NOTHING
                    """,
                    (
                        shipment.get("shipment_id"),
                        shipment.get("user_id"),
                        shipment.get("order_id"),
                        shipment.get("address"),
                    ),
                )
                if cursor.rowcount == 0:
                    # The ID is taken. The same record sent again is fine; a different record
                    # with this ID must not be merged into it. Roll back everything and let the
                    # relay retry until the existing record is deleted.
                    expected = (shipment.get("user_id"), shipment.get("order_id"), shipment.get("address"))
                    cursor.execute(
                        "SELECT user_id, order_id, address FROM shipments WHERE shipment_id = %s",
                        (shipment.get("shipment_id"),),
                    )
                    stored = cursor.fetchone()
                    if stored != expected:
                        logging.getLogger("delivery.ingest").error(
                            "ingest collision: msg_id=%s table=shipments id=%s stored_user_id=%s message_user_id=%s",
                            msg_id, shipment.get("shipment_id"), stored[0] if stored else None, shipment.get("user_id"),
                        )
                        raise HTTPException(
                            status_code=409,
                            detail={"status": "collision", "msg_id": msg_id, "table": "shipments",
                                    "id": shipment.get("shipment_id")},
                        )

                for owner_id in owner_ids:
                    cursor.execute(
                        """
                        INSERT INTO shipment_owners (shipment_id, user_id)
                        VALUES (%s, %s)
                        ON CONFLICT (shipment_id, user_id) DO NOTHING
                        """,
                        (shipment.get("shipment_id"), owner_id),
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
                    INSERT INTO lineage (
                        local_table, local_id, source_service, source_table,
                        source_id, msg_id, received_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, now())
                    """,
                    (
                        "shipments",
                        shipment.get("shipment_id"),
                        "shop",
                        "orders",
                        shipment.get("order_id"),
                        msg_id,
                    ),
                )

                marketing_payload = {
                    "shipment_id": shipment.get("shipment_id"),
                    "user_id": shipment.get("user_id"),
                    "order_id": shipment.get("order_id"),
                    "address": shipment.get("address"),
                    "co_owner_ids": shipment.get("co_owner_ids", []),
                }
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
                        "shipment_created",
                        json.dumps(owner_ids),
                        json.dumps(marketing_payload),
                    ),
                )
    except psycopg.errors.UniqueViolation:
        raise HTTPException(
            status_code=409,
            detail="A shipment with this ID already exists",
        )
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Database error: {exc}",
        )

    return {"status": "accepted", "msg_id": msg_id}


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


@app.post("/shipments", status_code=201)
def create_shipment(shipment: NewShipment):
    owner_ids = list(dict.fromkeys([shipment.user_id, *shipment.co_owner_ids]))
    try:
        with psycopg.connect(DATABASE_URL) as connection:
            with connection.cursor() as cursor:
                if GUARDS and not lock_owners(cursor, owner_ids):
                    raise HTTPException(status_code=410, detail="An owner is deleted")
                cursor.execute(
                    """
                    INSERT INTO shipments
                        (shipment_id, user_id, order_id, address)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (
                        shipment.shipment_id,
                        shipment.user_id,
                        shipment.order_id,
                        shipment.address,
                    ),
                )

                for owner_id in owner_ids:
                    cursor.execute(
                        """
                        INSERT INTO shipment_owners (shipment_id, user_id)
                        VALUES (%s, %s)
                        ON CONFLICT (shipment_id, user_id) DO NOTHING
                        """,
                        (shipment.shipment_id, owner_id),
                    )

                    cursor.execute(
                        """
                        INSERT INTO user_state (user_id, status)
                        VALUES (%s, 'active')
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (owner_id,),
                    )

    except psycopg.errors.UniqueViolation:
        raise HTTPException(
            status_code=409,
            detail="A shipment with this ID already exists",
        )

    return shipment.model_dump()


@app.get("/shipments/{shipment_id}")
def get_shipment(shipment_id: int):
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT shipment_id, user_id, order_id, address
                FROM shipments
                WHERE shipment_id = %s
                """,
                (shipment_id,),
            )
            shipment = cursor.fetchone()

            if shipment is None:
                raise HTTPException(
                    status_code=404,
                    detail="Shipment not found",
                )

            cursor.execute(
                "SELECT user_id FROM shipment_owners WHERE shipment_id = %s ORDER BY user_id",
                (shipment_id,),
            )
            owners = [row["user_id"] for row in cursor.fetchall()]

    shipment["owners"] = owners
    return shipment


@app.get("/shipments")
def get_shipments():
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT shipment_id, user_id, order_id, address
                FROM shipments
                ORDER BY shipment_id
                """
            )
            shipments = cursor.fetchall()

    for shipment in shipments:
        with psycopg.connect(
            DATABASE_URL,
            row_factory=dict_row,
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT user_id FROM shipment_owners WHERE shipment_id = %s ORDER BY user_id",
                    (shipment["shipment_id"],),
                )
                shipment["owners"] = [row["user_id"] for row in cursor.fetchall()]

    return {"shipments": shipments}


@app.delete("/users/{user_id}")
def delete_user(user_id: int):
    with psycopg.connect(DATABASE_URL) as connection:
        with connection.cursor() as cursor:
            if GUARDS:
                lock_for_delete(cursor, user_id)
            # Lock shared shipments before making ownership decisions.
            # Hold the parent-row locks until commit, in a consistent ID order.
            cursor.execute(
                """
                SELECT s.shipment_id
                FROM shipments s
                JOIN shipment_owners so
                  ON so.shipment_id = s.shipment_id
                WHERE so.user_id = %s
                ORDER BY s.shipment_id
                FOR UPDATE OF s
                """,
                (user_id,),
            )
            owned_shipments = [row[0] for row in cursor.fetchall()]

            for shipment_id in owned_shipments:
                cursor.execute(
                    """
                    SELECT user_id
                    FROM shipment_owners
                    WHERE shipment_id = %s AND user_id != %s
                    ORDER BY user_id
                    LIMIT 1
                    """,
                    (shipment_id, user_id),
                )
                replacement_owner = cursor.fetchone()
                if replacement_owner is not None:
                    cursor.execute(
                        "UPDATE shipments SET user_id = %s WHERE shipment_id = %s AND user_id = %s",
                        (replacement_owner[0], shipment_id, user_id),
                    )

            cursor.execute(
                "DELETE FROM shipment_owners WHERE user_id = %s",
                (user_id,),
            )

            cursor.execute(
                """
                SELECT shipment_id
                FROM shipments s
                WHERE NOT EXISTS (
                    SELECT 1 FROM shipment_owners so WHERE so.shipment_id = s.shipment_id
                )
                """
            )
            orphaned_shipments = [row[0] for row in cursor.fetchall()]

            cursor.execute(
                """
                DELETE FROM shipments s
                WHERE NOT EXISTS (
                    SELECT 1 FROM shipment_owners so WHERE so.shipment_id = s.shipment_id
                )
                """
            )
            shipments_deleted = cursor.rowcount

            scrub_outbox(cursor, user_id)

            cursor.execute(
                "DELETE FROM lineage WHERE local_table = 'shipments' AND local_id = ANY(%s)",
                (orphaned_shipments,),
            )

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
        "shipments_deleted": shipments_deleted,
    }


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
