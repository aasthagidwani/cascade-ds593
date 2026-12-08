
import json
import time
import secrets
import subprocess
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

SHOP = "http://localhost:8000"

USER_A = 1000000000 + secrets.randbelow(100000000)
USER_B = USER_A + 1

FUNCTION = f"race_pause_{USER_A}"
TRIGGER = f"race_trigger_{USER_A}"


def sql(query):
    return subprocess.check_output(
        [
            "docker", "compose", "exec", "-T", "shop-db",
            "psql", "-U", "cascade", "-d", "shop",
            "-v", "ON_ERROR_STOP=1", "-Atq", "-c", query,
        ],
        text=True,
    ).strip()


def request(method, path, data=None):
    req = urllib.request.Request(
        SHOP + path,
        data=json.dumps(data).encode() if data else None,
        headers={"Content-Type": "application/json"},
        method=method,
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def create_user(user_id):
    assert request("POST", "/users", {
        "user_id": user_id,
        "name": "Concurrency Test",
    }) == 201


def create_order(user_id):
    return request("POST", "/orders", {
        "order_id": user_id,
        "user_id": user_id,
        "product": "Test product",
        "address": "Test address",
    })


def delete_user(user_id):
    return request("DELETE", f"/users/{user_id}")


def wait_for_database(query, description):
    deadline = time.monotonic() + 5

    while time.monotonic() < deadline:
        if sql(query) == "t":
            return
        time.sleep(0.2)

    raise AssertionError(description)


def wait_for_pause():
    wait_for_database(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_stat_activity
            WHERE datname = current_database()
              AND wait_event = 'PgSleep'
        );
        """,
        "Test operation did not reach its pause",
    )


def wait_for_lock():
    wait_for_database(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_stat_activity
            WHERE datname = current_database()
              AND wait_event_type = 'Lock'
              AND query ILIKE '%user_state%'
        );
        """,
        "Expected operation was not observed waiting for a lock",
    )


def verify_deleted(user_id):
    remaining = sql(f"""
        SELECT
            (SELECT COUNT(*) FROM users
             WHERE user_id = {user_id})
          + (SELECT COUNT(*) FROM orders
             WHERE user_id = {user_id})
          + (SELECT COUNT(*) FROM order_owners
             WHERE user_id = {user_id})
          + (SELECT COUNT(*) FROM outbox
             WHERE {user_id} = ANY(owner_ids));
    """)

    assert remaining == "0", f"Leftover records: {remaining}"

    assert sql(f"""
        SELECT status FROM user_state
        WHERE user_id = {user_id};
    """) == "deleted"


create_user(USER_A)
create_user(USER_B)

try:
    # Temporary test function to pause operations.
    sql(f"""
        CREATE FUNCTION {FUNCTION}()
        RETURNS trigger AS $$
        BEGIN
            IF TG_TABLE_NAME = 'orders' THEN
                IF NEW.user_id = {USER_A} THEN
                    PERFORM pg_sleep(10);
                END IF;
            ELSIF TG_TABLE_NAME = 'user_state' THEN
                IF NEW.user_id = {USER_B}
                   AND NEW.status = 'deleted' THEN
                    PERFORM pg_sleep(10);
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;

        CREATE TRIGGER {TRIGGER}
        BEFORE INSERT ON orders
        FOR EACH ROW EXECUTE FUNCTION {FUNCTION}();

        CREATE TRIGGER {TRIGGER}
        BEFORE UPDATE ON user_state
        FOR EACH ROW EXECUTE FUNCTION {FUNCTION}();
    """)

    print("\n=== Test 1: Write starts first ===")

    with ThreadPoolExecutor(max_workers=2) as pool:
        write = pool.submit(create_order, USER_A)
        wait_for_pause()

        deletion = pool.submit(delete_user, USER_A)
        wait_for_lock()

        write_status = write.result()
        delete_status = deletion.result()

    print("Write status:", write_status)
    print("Delete status:", delete_status)

    assert write_status == 201
    assert delete_status == 200

    verify_deleted(USER_A)

    print("PASS: deletion waited for the write")
    print("PASS: no remaining records")

    print("\n=== Test 2: Deletion starts first ===")

    with ThreadPoolExecutor(max_workers=2) as pool:
        deletion = pool.submit(delete_user, USER_B)
        wait_for_pause()

        write = pool.submit(create_order, USER_B)
        wait_for_lock()

        delete_status = deletion.result()
        write_status = write.result()

    print("Delete status:", delete_status)
    print("Write status:", write_status)

    assert delete_status == 200
    assert write_status == 410

    verify_deleted(USER_B)

    print("PASS: write waited and was rejected")
    print("PASS: no remaining records")

    print("\nPASS: all concurrency tests passed")

finally:
    # Remove temporary testing mechanisms.
    sql(f"""
        DROP TRIGGER IF EXISTS {TRIGGER} ON orders;
        DROP TRIGGER IF EXISTS {TRIGGER} ON user_state;
        DROP FUNCTION IF EXISTS {FUNCTION}();
    """)
