import json
import os
from uuid import UUID, uuid4

import psycopg
from fastapi import FastAPI, HTTPException, Request
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

app = FastAPI()

DATABASE_URL = os.environ["DATABASE_URL"]
# Cascade evaluation overlay. Guards need READ COMMITTED (psycopg/PostgreSQL default).
GUARDS = os.environ.get("CASCADE_GUARDS") == "1"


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
            cursor.execute(
                "SELECT shipment_id FROM shipment_owners WHERE user_id = %s ORDER BY shipment_id",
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