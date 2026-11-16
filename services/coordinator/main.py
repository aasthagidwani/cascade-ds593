import os
from uuid import UUID, uuid4

import httpx
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, HTTPException

app = FastAPI()

DATABASE_URL = os.environ["DATABASE_URL"]

SERVICES = {
    "shop": "http://shop:8000",
    "delivery": "http://delivery:8000",
    "marketing": "http://marketing:8000",
}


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
            detail="Coordinator database is unavailable",
        )

    return {"service": "coordinator", "status": "running"}


@app.get("/deletions/{operation_id}")
def get_deletion(operation_id: UUID):
    with psycopg.connect(
        DATABASE_URL, row_factory=dict_row
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM deletion_tasks WHERE operation_id = %s",
                (operation_id,),
            )
            task = cursor.fetchone()

            if task is None:
                raise HTTPException(404, "Deletion request not found")

            cursor.execute(
                """
                SELECT service_name, status, attempts, last_error
                FROM deletion_targets
                WHERE operation_id = %s
                ORDER BY service_name
                """,
                (operation_id,),
            )
            targets = cursor.fetchall()

    complete = bool(targets) and all(
        target["status"] == "completed" for target in targets
    )

    return {
        "operation_id": str(operation_id),
        "user_id": task["user_id"],
        "status": "completed" if complete else "pending",
        "services": targets,
    }


@app.delete("/users/{user_id}")
def delete_user(user_id: int):
    operation_id = uuid4()

    # Save the request and its targets before making network calls.
    with psycopg.connect(DATABASE_URL) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO deletion_tasks (operation_id, user_id)
                VALUES (%s, %s)
                """,
                (operation_id, user_id),
            )

            for name in SERVICES:
                cursor.execute(
                    """
                    INSERT INTO deletion_targets
                        (operation_id, service_name)
                    VALUES (%s, %s)
                    """,
                    (operation_id, name),
                )

    # Attempt each service once.
    return get_deletion(operation_id)