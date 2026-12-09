"""Single-session behaviour of the lifecycle table, its trigger, and schema.apply."""
import uuid

import psycopg
import pytest
from psycopg import errors

from cascade_common import lifecycle, schema


def fields(conn, uid):
    return conn.execute(
        "SELECT status, deleted_at, operation_id FROM user_lifecycle WHERE user_id = %s", (uid,)
    ).fetchone()


def count_rows(conn):
    return conn.execute("SELECT count(*) FROM user_lifecycle").fetchone()[0]


def test_unknown_user_is_none_and_not_created(db):
    conn = db.connect()
    with conn.cursor() as cur:
        assert lifecycle.get_status(cur, 1) is None
    conn.commit()
    assert count_rows(conn) == 0


def test_first_write_creates_active_row(db):
    conn = db.connect()
    with conn.cursor() as cur:
        assert lifecycle.lock_for_write(cur, 7) is True
    conn.commit()
    other = db.connect()
    with other.cursor() as cur:
        assert lifecycle.get_status(cur, 7) == "active"
    assert fields(other, 7) == ("active", None, None)


def test_mark_deleted_twice_true_then_false_fields_unchanged(db):
    conn = db.connect()
    with conn.cursor() as cur:
        assert lifecycle.lock_for_write(cur, 3) is True
    conn.commit()
    op1, op2 = uuid.uuid4(), uuid.uuid4()
    with conn.cursor() as cur:
        assert lifecycle.mark_deleted(cur, 3, op1) is True
    conn.commit()
    first = fields(conn, 3)
    assert first[0] == "deleted" and first[1] is not None and first[2] == op1
    conn.commit()
    with conn.cursor() as cur:
        assert lifecycle.mark_deleted(cur, 3, op2) is False
    conn.commit()
    assert fields(conn, 3) == first


def test_tombstone_first_blocks_later_write(db):
    deleter = db.connect()
    with deleter.cursor() as cur:
        assert lifecycle.mark_deleted(cur, 5) is True
    deleter.commit()
    assert fields(deleter, 5)[0] == "deleted"
    writer = db.connect()
    with writer.cursor() as cur:
        assert lifecycle.lock_for_write(cur, 5) is False
        assert lifecycle.get_status(cur, 5) == "deleted"
    writer.rollback()


def test_multi_owner_any_deleted_owner_refuses(db):
    conn = db.connect()
    with conn.cursor() as cur:
        assert lifecycle.lock_for_write(cur, [1, 2]) is True
        conn.commit()
        assert lifecycle.mark_deleted(cur, 2) is True
        conn.commit()
        assert lifecycle.lock_for_write(cur, [1, 2]) is False
        assert lifecycle.lock_for_write(cur, (2, 1)) is False
        assert lifecycle.lock_for_write(cur, [1]) is True
        assert lifecycle.lock_for_write(cur, [3, 1, 3]) is True
    conn.commit()
    assert fields(conn, 3) == ("active", None, None)


def test_lock_for_write_rejects_empty(db):
    conn = db.connect()
    with conn.cursor() as cur, pytest.raises(ValueError):
        lifecycle.lock_for_write(cur, [])


@pytest.mark.parametrize("call", ["lock_for_write", "mark_deleted"])
def test_refuses_non_read_committed(db, call):
    conn = db.connect()
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    with conn.cursor() as cur, pytest.raises(RuntimeError, match="READ COMMITTED"):
        getattr(lifecycle, call)(cur, 9)
    conn.rollback()


# --- trigger -------------------------------------------------------------------------------

@pytest.fixture
def tombstone(db):
    conn = db.connect()
    with conn.cursor() as cur:
        assert lifecycle.mark_deleted(cur, 11, uuid.uuid4()) is True
        assert lifecycle.lock_for_write(cur, 12) is True
    conn.commit()
    return conn


STATEMENTS = {
    # status and deleted_at change together, so the CHECK passes and only the trigger can refuse.
    "reactivate": "UPDATE user_lifecycle SET status = 'active', deleted_at = NULL WHERE user_id = 11",
    "rewrite_tombstone": "UPDATE user_lifecycle SET operation_id = NULL WHERE user_id = 11",
    "delete_deleted": "DELETE FROM user_lifecycle WHERE user_id = 11",
    "delete_active": "DELETE FROM user_lifecycle WHERE user_id = 12",
    "renumber": "UPDATE user_lifecycle SET user_id = 99 WHERE user_id = 12",
    "truncate": "TRUNCATE user_lifecycle",
}


@pytest.mark.parametrize("name", sorted(STATEMENTS))
def test_trigger_refuses(tombstone, name):
    before = tombstone.execute("SELECT * FROM user_lifecycle ORDER BY user_id").fetchall()
    tombstone.commit()
    with pytest.raises(errors.RaiseException, match="user_lifecycle"):
        tombstone.execute(STATEMENTS[name])
    tombstone.rollback()
    assert tombstone.execute("SELECT * FROM user_lifecycle ORDER BY user_id").fetchall() == before


def test_trigger_allows_active_to_deleted(db):
    conn = db.connect()
    with conn.cursor() as cur:
        assert lifecycle.lock_for_write(cur, 13) is True
    conn.commit()
    conn.execute(
        "UPDATE user_lifecycle SET status = 'deleted', deleted_at = now() WHERE user_id = 13"
    )
    conn.commit()
    assert fields(conn, 13)[0] == "deleted"


# --- schema.apply --------------------------------------------------------------------------

def test_schema_apply_twice_is_idempotent(db):
    conn = db.connect()
    schema.apply(conn, "lifecycle")
    schema.apply(conn, "lifecycle")
    assert conn.execute(
        "SELECT count(*) FROM pg_trigger WHERE tgrelid = 'user_lifecycle'::regclass AND NOT tgisinternal"
    ).fetchone()[0] == 2  # row-level guard + truncate guard
    with conn.cursor() as cur:
        assert lifecycle.mark_deleted(cur, 1) is True
    conn.commit()
    schema.apply(conn, "lifecycle")
    assert fields(conn, 1)[0] == "deleted"  # re-apply keeps data
