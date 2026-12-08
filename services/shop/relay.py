import logging
import os
import time
from typing import Any

import httpx
import psycopg
from psycopg.rows import dict_row

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DATABASE_URL = os.environ["DATABASE_URL"]
DESTINATION_URLS = {
    "delivery": "http://delivery:8000",
    "marketing": "http://marketing:8000",
}
SERVICE_HEALTH_URL = os.environ.get("SERVICE_HEALTH_URL", "http://shop:8000/health")


def service_ready():
    """True only if this relay's own service answers /health with 200."""
    try:
        return httpx.get(SERVICE_HEALTH_URL, timeout=2.0).status_code == 200
    except Exception:
        return False


while True:
    # Hold all sends until the local service has finished its startup catch-up.
    if not service_ready():
        logging.info("service not ready, waiting")
        time.sleep(1)
        continue

    try:
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT msg_id, dest_service, msg_type, payload, attempts
                    FROM outbox
                    WHERE status = 'pending'
                      AND next_attempt_at <= now()
                    ORDER BY created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """
                )
                row = cursor.fetchone()

                if row is None:
                    time.sleep(1)
                    continue

                url = DESTINATION_URLS.get(row["dest_service"])
                if url is None:
                    logging.error("relay unknown destination: msg_id=%s dest=%s", row["msg_id"], row["dest_service"])
                    cursor.execute(
                        """
                        UPDATE outbox
                        SET status = 'pending', attempts = attempts + 1,
                            next_attempt_at = now() + interval '30 seconds',
                            last_error = %s
                        WHERE msg_id = %s
                        """,
                        (f"Unknown service: {row['dest_service']}", row["msg_id"]),
                    )
                    continue

                logging.info("relay attempt: msg_id=%s dest=%s attempts=%s", row["msg_id"], row["dest_service"], row["attempts"])
                try:
                    response = httpx.post(
                        f"{url}/ingest",
                        json={"msg_type": row["msg_type"], "payload": row["payload"]},
                        headers={"X-Msg-Id": str(row["msg_id"])},
                        timeout=5.0,
                    )
                except Exception as exc:
                    delay = min(30, 2 ** max(0, int(row["attempts"])))
                    cursor.execute(
                        """
                        UPDATE outbox
                        SET status = 'pending', attempts = attempts + 1,
                            next_attempt_at = now() + (%s || ' seconds')::interval,
                            last_error = %s
                        WHERE msg_id = %s
                        """,
                        (delay, str(exc), row["msg_id"]),
                    )
                    logging.info("relay result: msg_id=%s dest=%s status=retry delay=%s error=%s", row["msg_id"], row["dest_service"], delay, exc)
                    continue

                if 200 <= response.status_code < 300:
                    cursor.execute(
                        """
                        UPDATE outbox
                        SET status = 'sent', attempts = attempts + 1,
                            next_attempt_at = NULL, last_error = NULL
                        WHERE msg_id = %s
                        """,
                        (row["msg_id"],),
                    )
                    logging.info("relay result: msg_id=%s dest=%s status=success http=%s", row["msg_id"], row["dest_service"], response.status_code)
                else:
                    delay = min(30, 2 ** max(0, int(row["attempts"])))
                    cursor.execute(
                        """
                        UPDATE outbox
                        SET status = 'pending', attempts = attempts + 1,
                            next_attempt_at = now() + (%s || ' seconds')::interval,
                            last_error = %s
                        WHERE msg_id = %s
                        """,
                        (delay, f"HTTP {response.status_code}: {response.text[:200]}", row["msg_id"]),
                    )
                    logging.info("relay result: msg_id=%s dest=%s status=retry http=%s delay=%s error=%s", row["msg_id"], row["dest_service"], response.status_code, delay, response.text[:200])
    except Exception as exc:
        logging.exception("relay error: %s", exc)

    time.sleep(1)
