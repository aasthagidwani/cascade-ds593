"""Does the verifier see what it claims to see, and is the seeded state what the inventory says?

.\\eval\\run.ps1 C exec pytest -q -p no:cacheprovider tests
The first tests are pure; the "live" ones use the running stack and empty it.
"""
import pytest

from harness import rq1, stack, verifier
from harness import workload as w


def state(**tables):
    return {tuple(name.split("__")): rows for name, rows in tables.items()}


@pytest.mark.parametrize("table,row", [
    ("orders", {"user_id": 7}),
    ("outbox", {"owner_ids": [7], "payload": {}, "status": "sent"}),
    ("outbox", {"owner_ids": [], "payload": {"user_id": 7}, "status": "purged"}),
    ("outbox", {"owner_ids": [], "payload": {"co_owner_ids": [7]}}),
    ("anything_new", {"note": "copy of CNRY7Z item"}),
    ("user_state", {"user_id": 7, "note": "CNRY7Z"}),
    ("lineage", {"local_id": 1000}),
])
def test_residue_detects_planted_leftover(table, row):
    found = verifier.residue({7}, {1000: 7}, state(**{f"shop__{table}": [row]}))
    assert found == [{"service": "shop", "table": table, "user_id": 7}]


def test_residue_ignores_tombstones_and_other_users():
    rows = state(shop__user_state=[{"user_id": 7, "status": "deleted"}],
                 shop__orders=[{"user_id": 71, "product": "CNRY71Z item"}],
                 coordinator__deletion_tasks=[{"user_id": 7}])
    assert verifier.residue({7}, {}, rows) == []


def test_collateral_reports_missing_and_changed():
    inventory = w.Inventory()
    inventory.user(1)
    inventory.user(2)
    rows = state(shop__users=[{"user_id": 1, "name": "overwritten"}])
    assert verifier.collateral(inventory, {1, 2}, rows) == ["changed shop.users 1", "missing shop.users 2"]


@pytest.mark.parametrize("mode,polls", [("C", 2), ("final", 3)])
def test_partial_is_awaited_only_in_final(monkeypatch, mode, polls):
    """One poll sees 'partial', then 'completed'; the last call collects the result."""
    seen = []

    def targets(operations):
        seen.append(None)
        return [{"status": "partial" if len(seen) == 1 else "completed"}]

    monkeypatch.setattr(stack, "MODE", mode)
    monkeypatch.setattr(w, "targets", targets)
    w.wait_terminal(["operation"])
    assert len(seen) == polls


# --- live -----------------------------------------------------------------------------------

@pytest.fixture
def load():
    stack.reset()
    yield w.Workload(3)
    stack.reset()


def test_bulk_seed_matches_inventory(load):
    load.bulk_seed(4, 3)
    assert verifier.collateral(load.inventory, set(load.users)) == []


def test_api_populate_matches_inventory(load):
    load.populate(3, 2)
    assert verifier.collateral(load.inventory, set(load.users)) == []


def test_bulk_seeded_redelivery_is_a_duplicate(load):
    load.bulk_seed(2, 1)
    for m in rq1.queued("shop") + rq1.queued("delivery"):
        response = stack.http.post(stack.url(m["dest_service"], "/ingest"),
                                   json={"msg_type": m["msg_type"], "payload": m["payload"]},
                                   headers={"X-Msg-Id": str(m["msg_id"])})
        assert response.json()["status"] == "duplicate"


def test_deletion_leaves_others_and_damage_is_noticed(load):
    load.bulk_seed(3, 2)
    owners = load.inventory.owner_of()
    assert {r["service"] for r in verifier.residue({1}, owners)} == set(stack.SERVICES)
    operation = w.request_deletion(1)
    assert w.completed_users(w.wait_terminal([operation])) == {1}
    assert verifier.collateral(load.inventory, {2, 3}) == []
    stack.query("marketing", "DELETE FROM purchases WHERE user_id = 2")
    assert verifier.collateral(load.inventory, {2, 3})
