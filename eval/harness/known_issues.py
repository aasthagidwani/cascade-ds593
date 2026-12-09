"""Reproduce the two application issues named in README.md.   python -m harness.known_issues

Neither is part of the RQ results. Both empty the stack first. They reproduce the measured version (mode
C); on the final application the first is expected to fail at order creation (404, the D1 fix).
"""
from concurrent.futures import ThreadPoolExecutor

import httpx

from . import stack

PURCHASES = 32


def delete_with_unknown_co_owner() -> list[int]:
    """User 1 is the primary owner of an order whose only co-owner, 2, has no user row."""
    stack.http.post(stack.url("shop", "/users"), json={"user_id": 1, "name": "synthetic"}).raise_for_status()
    stack.http.post(stack.url("shop", "/orders"), json={
        "order_id": 1, "user_id": 1, "product": "p", "address": "a", "co_owner_ids": [2]}).raise_for_status()
    # A new connection per attempt: the server drops the connection after an unhandled error.
    return [httpx.delete(stack.url("shop", "/users/1"), timeout=10).status_code for _ in range(3)]


def concurrent_purchases(uid: int) -> tuple[int, int]:
    """(purchases accepted, purchase_count in the derived profile) for one user, no deletion."""
    def buy(i):
        return stack.http.post(stack.url("marketing", "/purchases"), json={
            "purchase_id": uid * 100 + i, "user_id": uid, "order_id": i, "product": "p", "source": "api",
        }).status_code

    with ThreadPoolExecutor(PURCHASES) as pool:
        accepted = list(pool.map(buy, range(1, PURCHASES + 1))).count(201)
    return accepted, stack.http.get(stack.url("marketing", f"/users/{uid}/profile")).json()["purchase_count"]


def main():
    stack.reset()
    print(f"mode {stack.MODE}")
    print(f"delete with unknown co-owner, three attempts: {delete_with_unknown_co_owner()}")
    for uid in (10, 11, 12):
        accepted, counted = concurrent_purchases(uid)
        print(f"concurrent purchases: {accepted} accepted, profile counts {counted}")
    stack.reset()


if __name__ == "__main__":
    main()
