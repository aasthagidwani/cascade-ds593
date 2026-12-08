"""The coordinator's own worker with a configurable retry limit (1 = one-shot baseline)."""
import logging
import os
import sys
import time

sys.path.insert(0, "/app")

import psycopg
import worker

worker.MAX_ATTEMPTS = int(os.environ["MAX_ATTEMPTS"])
logging.info("MAX_ATTEMPTS=%s", worker.MAX_ATTEMPTS)

while True:
    try:
        if not worker.process_one():
            time.sleep(1)
    except psycopg.Error:
        logging.exception("Database error; trying again shortly")
        time.sleep(3)
