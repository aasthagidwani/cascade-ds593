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
            detail="Delivery database is unavailable",
        )

    return {"service": "delivery", "status": "running"}

class NewShipment(BaseModel):
    shipment_id: int = Field(gt=0)
    user_id: int = Field(gt=0)
    order_id: int = Field(gt=0)
    address: str = Field(min_length=1, max_length=300)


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
    try:
        with psycopg.connect(DATABASE_URL) as connection:
            with connection.cursor() as cursor:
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
                cursor.execute(
                    """
                    INSERT INTO user_state (user_id, status)
                    VALUES (%s, 'active')
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (shipment.user_id,),
                )
    except psycopg.errors.UniqueViolation:
        raise HTTPException(
            status_code=409,
            detail="A shipment with this ID already exists",
        )

    return shipment.model_dump()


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

    return {"shipments": shipments}

@app.delete("/users/{user_id}")
def delete_user(user_id: int):
    with psycopg.connect(DATABASE_URL) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM shipments WHERE user_id = %s",
                (user_id,),
            )
            shipments_deleted = cursor.rowcount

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