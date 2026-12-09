import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("marketing.catchup")

DATABASE_URL = os.environ["DATABASE_URL"]
# Cascade evaluation overlay. Guards need READ COMMITTED (psycopg/PostgreSQL default).
GUARDS = os.environ.get("CASCADE_GUARDS") == "1"

# Startup catch-up: until READY, every endpoint (including /health) answers 503.
COORDINATOR_URL = os.environ.get("COORDINATOR_URL", "http://coordinator:8000").rstrip("/")
SERVICE_NAME = "marketing"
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
            detail="Marketing database is unavailable",
        )

    return {"service": "marketing", "status": "running"}


# Namespace for per-user profile advisory locks: pg_advisory_xact_lock(PROFILE_LOCK_NS, user_id).
# The two-int4 key space never overlaps single-bigint advisory keys.
PROFILE_LOCK_NS = 0x50524F46  # "PROF"


def recompute_profiles(cursor, user_ids):
    """Recompute the derived profile of each user, one writer per user at a time.

    Takes a transaction-scoped advisory lock per user in ascending user_id order, after
    the caller's user_state guard locks, and holds it until commit. A concurrent writer
    for the same user therefore counts only after this transaction has committed, so it
    cannot overwrite the profile with a stale purchase_count or last_product."""
    ids = sorted({user_id for user_id in user_ids if user_id is not None})
    for user_id in ids:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s::integer, %s::integer)",
            (PROFILE_LOCK_NS, user_id),
        )
    for user_id in ids:
        recompute_profile(cursor, user_id)


def recompute_profile(cursor, user_id: int):
    cursor.execute(
        """
        SELECT COUNT(*) AS purchase_count
        FROM purchase_owners
        WHERE user_id = %s
        """,
        (user_id,),
    )
    purchase_count = cursor.fetchone()[0]

    if purchase_count == 0:
        cursor.execute(
            "DELETE FROM profiles WHERE user_id = %s",
            (user_id,),
        )
        return

    cursor.execute(
        """
        SELECT p.product
        FROM purchase_owners po
        JOIN purchases p ON p.purchase_id = po.purchase_id
        WHERE po.user_id = %s
        ORDER BY p.purchase_id DESC
        LIMIT 1
        """,
        (user_id,),
    )
    last_product = cursor.fetchone()

    cursor.execute(
        """
        INSERT INTO profiles (user_id, purchase_count, last_product, updated_at)
        VALUES (%s, %s, %s, now())
        ON CONFLICT (user_id)
        DO UPDATE SET
            purchase_count = EXCLUDED.purchase_count,
            last_product = EXCLUDED.last_product,
            updated_at = now()
        """,
        (user_id, purchase_count, last_product[0] if last_product else None),
    )


class NewPurchase(BaseModel):
    purchase_id: int = Field(gt=0)
    user_id: int = Field(gt=0)
    order_id: int = Field(gt=0)
    product: str = Field(min_length=1, max_length=100)
    source: str = Field(min_length=1, max_length=100)
    co_owner_ids: list[int] = Field(default_factory=list)


@app.post("/purchases", status_code=201)
def create_purchase(purchase: NewPurchase):
    owner_ids = list(dict.fromkeys([purchase.user_id, *purchase.co_owner_ids]))

    try:
        with psycopg.connect(DATABASE_URL) as connection:
            with connection.cursor() as cursor:
                if GUARDS and not lock_owners(cursor, owner_ids):
                    raise HTTPException(status_code=410, detail="An owner is deleted")
                cursor.execute(
                    """
                    INSERT INTO purchases (purchase_id, user_id, order_id, product, source)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        purchase.purchase_id,
                        purchase.user_id,
                        purchase.order_id,
                        purchase.product,
                        purchase.source,
                    ),
                )

                for owner_id in owner_ids:
                    cursor.execute(
                        """
                        INSERT INTO purchase_owners (purchase_id, user_id)
                        VALUES (%s, %s)
                        ON CONFLICT (purchase_id, user_id) DO NOTHING
                        """,
                        (purchase.purchase_id, owner_id),
                    )

                    cursor.execute(
                        """
                        INSERT INTO user_state (user_id, status)
                        VALUES (%s, 'active')
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (owner_id,),
                    )

                recompute_profiles(cursor, owner_ids)
    except psycopg.errors.UniqueViolation:
        raise HTTPException(
            status_code=409,
            detail="A purchase with this ID already exists",
        )
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Database error: {exc}",
        )

    return {
        "purchase_id": purchase.purchase_id,
        "user_id": purchase.user_id,
        "order_id": purchase.order_id,
        "product": purchase.product,
        "source": purchase.source,
        "co_owner_ids": purchase.co_owner_ids,
    }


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
    owner_ids = list(dict.fromkeys([payload.get("user_id"), *payload.get("co_owner_ids", [])]))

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
                    return {"status": "rejected", "msg_id": msg_id, "msg_type": msg.msg_type}

                if msg.msg_type == "purchase_created":
                    cursor.execute(
                        """
                        INSERT INTO purchases (purchase_id, user_id, order_id, product, source)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (purchase_id) DO NOTHING
                        """,
                        (
                            payload.get("purchase_id"),
                            payload.get("user_id"),
                            payload.get("order_id"),
                            payload.get("product"),
                            payload.get("source"),
                        ),
                    )
                    if cursor.rowcount == 0:
                        # The ID is taken. The same record sent again is fine; a different
                        # record with this ID must not be merged into it. Roll back everything
                        # and let the relay retry until the existing record is deleted.
                        expected = (payload.get("user_id"), payload.get("order_id"),
                                    payload.get("product"), payload.get("source"))
                        cursor.execute(
                            "SELECT user_id, order_id, product, source FROM purchases WHERE purchase_id = %s",
                            (payload.get("purchase_id"),),
                        )
                        stored = cursor.fetchone()
                        if stored != expected:
                            logging.getLogger("marketing.ingest").error(
                                "ingest collision: msg_id=%s table=purchases id=%s stored_user_id=%s message_user_id=%s",
                                msg_id, payload.get("purchase_id"), stored[0] if stored else None, payload.get("user_id"),
                            )
                            raise HTTPException(
                                status_code=409,
                                detail={"status": "collision", "msg_id": msg_id, "table": "purchases",
                                        "id": payload.get("purchase_id")},
                            )

                    for owner_id in owner_ids:
                        cursor.execute(
                            """
                            INSERT INTO purchase_owners (purchase_id, user_id)
                            VALUES (%s, %s)
                            ON CONFLICT (purchase_id, user_id) DO NOTHING
                            """,
                            (payload.get("purchase_id"), owner_id),
                        )

                        cursor.execute(
                            """
                            INSERT INTO user_state (user_id, status)
                            VALUES (%s, 'active')
                            ON CONFLICT (user_id) DO NOTHING
                            """,
                            (owner_id,),
                        )

                    recompute_profiles(cursor, owner_ids)

                    cursor.execute(
                        """
                        INSERT INTO lineage (
                            local_table, local_id, source_service, source_table,
                            source_id, msg_id, received_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, now())
                        """,
                        (
                            "purchases",
                            payload.get("purchase_id"),
                            "shop",
                            "orders",
                            payload.get("order_id"),
                            msg_id,
                        ),
                    )

                elif msg.msg_type == "shipment_created":
                    event_id = payload.get("shipment_id")
                    cursor.execute(
                        """
                        INSERT INTO delivery_events (
                            event_id, shipment_id, user_id, order_id, address, source, received_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, now())
                        ON CONFLICT (event_id) DO NOTHING
                        """,
                        (
                            event_id,
                            payload.get("shipment_id"),
                            payload.get("user_id"),
                            payload.get("order_id"),
                            payload.get("address"),
                            "delivery",
                        ),
                    )
                    if cursor.rowcount == 0:
                        # Same rule as purchases above.
                        expected = (payload.get("user_id"), payload.get("order_id"), payload.get("address"))
                        cursor.execute(
                            "SELECT user_id, order_id, address FROM delivery_events WHERE event_id = %s",
                            (event_id,),
                        )
                        stored = cursor.fetchone()
                        if stored != expected:
                            logging.getLogger("marketing.ingest").error(
                                "ingest collision: msg_id=%s table=delivery_events id=%s stored_user_id=%s message_user_id=%s",
                                msg_id, event_id, stored[0] if stored else None, payload.get("user_id"),
                            )
                            raise HTTPException(
                                status_code=409,
                                detail={"status": "collision", "msg_id": msg_id, "table": "delivery_events",
                                        "id": event_id},
                            )

                    for owner_id in owner_ids:
                        cursor.execute(
                            """
                            INSERT INTO delivery_event_owners (event_id, user_id)
                            VALUES (%s, %s)
                            ON CONFLICT (event_id, user_id) DO NOTHING
                            """,
                            (event_id, owner_id),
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
                            "delivery_events",
                            event_id,
                            "delivery",
                            "shipments",
                            payload.get("shipment_id"),
                            msg_id,
                        ),
                    )
                else:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Unsupported msg_type: {msg.msg_type}",
                    )
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Database error: {exc}",
        )

    return {"status": "accepted", "msg_id": msg_id, "msg_type": msg.msg_type}


@app.get("/purchases")
def get_purchases():
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT purchase_id, user_id, order_id, product, source
                FROM purchases
                ORDER BY purchase_id
                """
            )
            purchases = cursor.fetchall()

    for purchase in purchases:
        with psycopg.connect(
            DATABASE_URL,
            row_factory=dict_row,
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT user_id FROM purchase_owners WHERE purchase_id = %s ORDER BY user_id",
                    (purchase["purchase_id"],),
                )
                purchase["owners"] = [row["user_id"] for row in cursor.fetchall()]

    return {"purchases": purchases}


@app.get("/purchases/{purchase_id}")
def get_purchase(purchase_id: int):
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT purchase_id, user_id, order_id, product, source
                FROM purchases
                WHERE purchase_id = %s
                """,
                (purchase_id,),
            )
            purchase = cursor.fetchone()

            if purchase is None:
                raise HTTPException(
                    status_code=404,
                    detail="Purchase not found",
                )

            cursor.execute(
                "SELECT user_id FROM purchase_owners WHERE purchase_id = %s ORDER BY user_id",
                (purchase_id,),
            )
            purchase["owners"] = [row["user_id"] for row in cursor.fetchall()]

    return purchase


@app.get("/users/{user_id}/profile")
def get_profile(user_id: int):
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT user_id, purchase_count, last_product, updated_at
                FROM profiles
                WHERE user_id = %s
                """,
                (user_id,),
            )
            profile = cursor.fetchone()

    if profile is None:
        raise HTTPException(
            status_code=404,
            detail="Profile not found",
        )

    return profile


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
            # Lock shared purchases before making ownership decisions.
            # Hold the parent-row locks until commit, in a consistent ID order.
            cursor.execute(
                """
                SELECT p.purchase_id
                FROM purchases p
                JOIN purchase_owners po
                  ON po.purchase_id = p.purchase_id
                WHERE po.user_id = %s
                ORDER BY p.purchase_id
                FOR UPDATE OF p
                """,
                (user_id,),
            )
            owned_purchases = [row[0] for row in cursor.fetchall()]
            cursor.execute(
                """
                SELECT DISTINCT user_id FROM purchase_owners
                WHERE purchase_id = ANY(%s) AND user_id != %s
                ORDER BY user_id
                """,
                (owned_purchases, user_id),
            )
            co_owners = [row[0] for row in cursor.fetchall()]

            for purchase_id in owned_purchases:
                cursor.execute(
                    """
                    SELECT user_id
                    FROM purchase_owners
                    WHERE purchase_id = %s AND user_id != %s
                    ORDER BY user_id
                    LIMIT 1
                    """,
                    (purchase_id, user_id),
                )
                replacement_owner = cursor.fetchone()
                if replacement_owner is not None:
                    cursor.execute(
                        "UPDATE purchases SET user_id = %s WHERE purchase_id = %s AND user_id = %s",
                        (replacement_owner[0], purchase_id, user_id),
                    )

            cursor.execute(
                "DELETE FROM purchase_owners WHERE user_id = %s",
                (user_id,),
            )

            cursor.execute(
                """
                SELECT purchase_id
                FROM purchases p
                WHERE NOT EXISTS (
                    SELECT 1 FROM purchase_owners po WHERE po.purchase_id = p.purchase_id
                )
                ORDER BY purchase_id
                """
            )
            deleted_purchases = [row[0] for row in cursor.fetchall()]

            cursor.execute(
                """
                DELETE FROM purchases p
                WHERE NOT EXISTS (
                    SELECT 1 FROM purchase_owners po WHERE po.purchase_id = p.purchase_id
                )
                """
            )
            purchases_deleted = cursor.rowcount

            if deleted_purchases:
                cursor.execute(
                    "DELETE FROM lineage WHERE local_table = 'purchases' AND local_id = ANY(%s)",
                    (deleted_purchases,),
                )

            # Lock shared delivery events before making ownership decisions.
            # Hold the parent-row locks until commit, in a consistent ID order.
            cursor.execute(
                """
                SELECT e.event_id
                FROM delivery_events e
                JOIN delivery_event_owners deo
                  ON deo.event_id = e.event_id
                WHERE deo.user_id = %s
                ORDER BY e.event_id
                FOR UPDATE OF e
                """,
                (user_id,),
            )
            owned_events = [row[0] for row in cursor.fetchall()]

            for event_id in owned_events:
                cursor.execute(
                    """
                    SELECT user_id
                    FROM delivery_event_owners
                    WHERE event_id = %s AND user_id != %s
                    ORDER BY user_id
                    LIMIT 1
                    """,
                    (event_id, user_id),
                )
                replacement_owner = cursor.fetchone()
                if replacement_owner is not None:
                    cursor.execute(
                        "UPDATE delivery_events SET user_id = %s WHERE event_id = %s AND user_id = %s",
                        (replacement_owner[0], event_id, user_id),
                    )

            cursor.execute(
                "DELETE FROM delivery_event_owners WHERE user_id = %s",
                (user_id,),
            )

            cursor.execute(
                """
                SELECT event_id
                FROM delivery_events e
                WHERE NOT EXISTS (
                    SELECT 1 FROM delivery_event_owners deo WHERE deo.event_id = e.event_id
                )
                ORDER BY event_id
                """
            )
            deleted_events = [row[0] for row in cursor.fetchall()]

            cursor.execute(
                """
                DELETE FROM delivery_events e
                WHERE NOT EXISTS (
                    SELECT 1 FROM delivery_event_owners deo WHERE deo.event_id = e.event_id
                )
                """
            )

            if deleted_events:
                cursor.execute(
                    "DELETE FROM lineage WHERE local_table = 'delivery_events' AND local_id = ANY(%s)",
                    (deleted_events,),
                )

            cursor.execute(
                "DELETE FROM profiles WHERE user_id = %s",
                (user_id,),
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

            if GUARDS and co_owners:
                # Never wait here (we hold this user's FOR UPDATE: waiting could deadlock with a
                # co-owner's deletion). A co-owner locked by its own deletion is skipped, so we
                # cannot recreate its profile after that deletion removed it.
                cursor.execute(
                    """
                    SELECT user_id FROM user_state
                    WHERE user_id = ANY(%s) AND status = 'active'
                    ORDER BY user_id FOR SHARE SKIP LOCKED
                    """,
                    (co_owners,),
                )
                co_owners = [row[0] for row in cursor.fetchall()]

            recompute_profiles(cursor, co_owners)

    return {
        "user_id": user_id,
        "purchases_deleted": purchases_deleted,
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
