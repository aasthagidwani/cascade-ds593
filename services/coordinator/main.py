
import os
from uuid import UUID, uuid4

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
                raise HTTPException(
                    status_code=404,
                    detail="Deletion request not found",
                )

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

    if targets and all(
        target["status"] == "completed" for target in targets
    ):
        overall_status = "completed"
    elif any(
        target["status"] == "partial" for target in targets
    ):
        overall_status = "partial"
    else:
        overall_status = "pending"

    return {
        "operation_id": str(operation_id),
        "user_id": task["user_id"],
        "status": overall_status,
        "services": targets,
    }


@app.delete("/users/{user_id}")
def delete_user(user_id: int):
    operation_id = uuid4()

    # Save the request before the worker processes it.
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

    # The background worker processes pending deletions.
    return get_deletion(operation_id)


@app.post("/services/{service_name}/recovered")
def service_recovered(service_name: str):
    if service_name not in SERVICES:
        raise HTTPException(
            status_code=404,
            detail="Unknown service",
        )

    with psycopg.connect(DATABASE_URL) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE deletion_targets
                SET status = 'pending',
                    next_attempt_at = NOW()
                WHERE service_name = %s
                  AND status = 'partial'
                """,
                (service_name,),
            )
            requeued = cursor.rowcount

    return {
        "service": service_name,
        "requeued_deletions": requeued,
    }


@app.get("/services/{service_name}/pending")
def get_pending_deletions(service_name: str):
    if service_name not in SERVICES:
        raise HTTPException(
            status_code=404,
            detail="Unknown service",
        )

    try:
        with psycopg.connect(
            DATABASE_URL,
            row_factory=dict_row,
            connect_timeout=3,
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT task.operation_id, task.user_id
                    FROM deletion_tasks AS task
                    JOIN deletion_targets AS target
                      ON task.operation_id = target.operation_id
                    WHERE target.service_name = %s
                      AND target.status IN ('pending', 'partial')
                    ORDER BY task.created_at, task.operation_id
                    """,
                    (service_name,),
                )
                tasks = cursor.fetchall()

    except psycopg.OperationalError:
        raise HTTPException(
            status_code=503,
            detail="Coordinator database is unavailable",
        )

    return [
        {
            "operation_id": str(task["operation_id"]),
            "user_id": task["user_id"],
        }
        for task in tasks
    ]
