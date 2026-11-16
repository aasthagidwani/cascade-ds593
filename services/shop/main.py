import os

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

@app.delete("/users/{user_id}")
def delete_user(user_id: int):
    with psycopg.connect(DATABASE_URL) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM orders WHERE user_id = %s",
                (user_id,),
            )
            orders_deleted = cursor.rowcount

            cursor.execute(
                "DELETE FROM users WHERE user_id = %s",
                (user_id,),
            )
            users_deleted = cursor.rowcount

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


@app.post("/orders", status_code=201)
def create_order(order: NewOrder):
    try:
        with psycopg.connect(DATABASE_URL) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO orders (order_id, user_id, product)
                    VALUES (%s, %s, %s)
                    """,
                    (order.order_id, order.user_id, order.product),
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
    }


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

    return {"orders": orders}