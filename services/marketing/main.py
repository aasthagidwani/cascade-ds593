import os

import psycopg
from fastapi import FastAPI, HTTPException
from psycopg.rows import dict_row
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
            detail="Marketing database is unavailable",
        )

    return {"service": "marketing", "status": "running"}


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

                for owner_id in owner_ids:
                    recompute_profile(cursor, owner_id)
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
            cursor.execute(
                "SELECT purchase_id FROM purchase_owners WHERE user_id = %s ORDER BY purchase_id",
                (user_id,),
            )
            owned_purchases = [row[0] for row in cursor.fetchall()]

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
                DELETE FROM purchases p
                WHERE NOT EXISTS (
                    SELECT 1 FROM purchase_owners po WHERE po.purchase_id = p.purchase_id
                )
                """
            )
            purchases_deleted = cursor.rowcount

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

            cursor.execute(
                "SELECT DISTINCT user_id FROM purchase_owners ORDER BY user_id"
            )
            remaining_owners = [row[0] for row in cursor.fetchall()]

            for owner_id in remaining_owners:
                recompute_profile(cursor, owner_id)

    return {
        "user_id": user_id,
        "purchases_deleted": purchases_deleted,
    }
