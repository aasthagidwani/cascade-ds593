
import logging
import time
from datetime import timedelta

import httpx
import psycopg
from psycopg.rows import dict_row

from main import DATABASE_URL, SERVICES

logging.basicConfig(level=logging.INFO)

MAX_ATTEMPTS = 5
RECOVERY_CHECK_INTERVAL = 5


def recover_partial_deletions():
    # Find services with unfinished deletions.
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
        connect_timeout=3,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT DISTINCT service_name
                FROM deletion_targets
                WHERE status = 'partial'
                  AND next_attempt_at <= NOW()
                """
            )
            services = cursor.fetchall()

    for service in services:
        name = service["service_name"]
        address = SERVICES.get(name)

        if address is None:
            continue

        # Check whether the service is available again.
        try:
            response = httpx.get(
                f"{address}/health",
                timeout=3.0,
            )
            response.raise_for_status()
        except httpx.HTTPError:
            continue

        # Resume unfinished deletions for healthy services.
        with psycopg.connect(
            DATABASE_URL,
            connect_timeout=3,
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE deletion_targets
                    SET status = 'pending',
                        next_attempt_at = NOW()
                    WHERE service_name = %s
                      AND status = 'partial'
                      AND next_attempt_at <= NOW()
                    """,
                    (name,),
                )
                requeued = cursor.rowcount

        if requeued:
            logging.info(
                "Service %s recovered: requeued %s deletions",
                name,
                requeued,
            )


def process_one():
    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
        connect_timeout=3,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT target.operation_id,
                       target.service_name,
                       target.attempts,
                       task.user_id
                FROM deletion_targets AS target
                JOIN deletion_tasks AS task
                  ON task.operation_id = target.operation_id
                WHERE target.status = 'pending'
                  AND target.next_attempt_at <= NOW()
                ORDER BY target.next_attempt_at
                LIMIT 1
                FOR UPDATE OF target SKIP LOCKED
                """
            )
            target = cursor.fetchone()

            if target is None:
                return False

            error_message = None
            address = SERVICES[target["service_name"]]

            try:
                with httpx.Client(timeout=5.0) as client:
                    response = client.delete(
                        f"{address}/users/{target['user_id']}"
                    )
                    response.raise_for_status()
            except httpx.HTTPError as error:
                error_message = str(error)

            attempts = target["attempts"] + 1
            succeeded = error_message is None

            if succeeded:
                status = "completed"
            elif attempts >= MAX_ATTEMPTS:
                status = "partial"
            else:
                status = "pending"

            # Increase the wait after failures, up to 30 seconds.
            delay = min(2 ** min(attempts, 5), 30)

            cursor.execute(
                """
                UPDATE deletion_targets
                SET status = %s,
                    attempts = %s,
                    last_error = %s,
                    next_attempt_at = clock_timestamp() + %s,
                    completed_at =
                        CASE WHEN %s THEN clock_timestamp()
                             ELSE NULL END
                WHERE operation_id = %s
                  AND service_name = %s
                """,
                (
                    status,
                    attempts,
                    error_message,
                    timedelta(seconds=delay),
                    succeeded,
                    target["operation_id"],
                    target["service_name"],
                ),
            )

    logging.info(
        "User %s, service %s: %s (attempt %s)",
        target["user_id"],
        target["service_name"],
        status,
        attempts,
    )
    return True


if __name__ == "__main__":
    next_recovery_check = 0.0

    while True:
        try:
            if time.monotonic() >= next_recovery_check:
                recover_partial_deletions()
                next_recovery_check = (
                    time.monotonic() + RECOVERY_CHECK_INTERVAL
                )

            if not process_one():
                time.sleep(1)

        except psycopg.Error:
            logging.exception(
                "Database error; trying again shortly"
            )
            time.sleep(3)
