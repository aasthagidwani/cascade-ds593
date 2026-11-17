import json
import os
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI()

DATABASE_URL = os.environ["DATABASE_URL"]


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
            cursor.execute(
                "SELECT order_id FROM order_owners WHERE user_id = %s ORDER BY order_id",
                (user_id,),
            )
            owned_orders = [row[0] for row in cursor.fetchall()]

            for order_id in owned_orders:
                cursor.execute(
                    """
                    SELECT user_id
                    FROM order_owners
                    WHERE order_id = %s AND user_id != %s
                    ORDER BY user_id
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

            cursor.execute(
                "SELECT msg_id, owner_ids FROM outbox WHERE status = 'pending'"
            )
            for msg_id, owners in cursor.fetchall():
                if user_id not in owners:
                    continue
                remaining_owners = [owner for owner in owners if owner != user_id]
                if remaining_owners:
                    cursor.execute(
                        "UPDATE outbox SET owner_ids = %s, status = 'pending' WHERE msg_id = %s",
                        (remaining_owners, msg_id),
                    )
                else:
                    cursor.execute(
                        "UPDATE outbox SET owner_ids = %s, status = 'purged', next_attempt_at = NULL, last_error = 'deleted user removed from owners' WHERE msg_id = %s",
                        ([], msg_id),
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