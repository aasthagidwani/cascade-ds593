# Cascade Design Notes

This file records the design decisions behind Cascade. It describes what is built now and marks what is still planned.

## Services and data

| Service | Tables | Personal data |
|---|---|---|
| shop | users, orders, order_owners, user_state | name, what a user ordered |
| delivery | shipments, shipment_owners, user_state | address, what was shipped |
| marketing (planned) | purchase copies, per-user profile, owners, user_state | purchase history, derived profile |
| coordinator | deletion_tasks, deletion_targets | user IDs only |

Each service has its own PostgreSQL database. User IDs are integers and are never reused.

## Deletion inside one service

Each service exposes `DELETE /users/{user_id}`. In a single database transaction it:

1. removes the user's ownership rows (order_owners or shipment_owners)
2. deletes records that no longer have any owner
3. reassigns the primary `user_id` column on records that still have other owners
4. deletes the user's own row (shop `users`)
5. marks the user as deleted in `user_state`

Calling it again for the same user does nothing new and still returns success. Calling it for a user the service has never seen still records them as deleted, so a late message can't create them later.

## Multi-owner policy

Some records belong to more than one user, for example a household order.

- When one owner is deleted, their ownership link is removed.
- The record itself is deleted only when its last owner is deleted.
- Records owned only by the deleted user are deleted right away.

**Shared fields.** A kept shipment still holds its delivery address. We treat a shared record's fields as belonging to all of its owners, so the address stays for the remaining owner. Fields that belong to one specific person should not be stored on a shared record. This is a known limit of the policy.

## Per-user state (tombstones)

Each service keeps one `user_state` row per user:

- `status`: `active` or `deleted`
- `tombstoned_at`: when the user was deleted

The row is created the first time a user appears in that service and is never removed. Deletion sets it to `deleted` in the same transaction as the data deletion. It costs a small amount of storage per deleted user, which we will measure.

Right now nothing reads this table to block writes. The write guards (planned) will use it.

## Coordinator

`DELETE /users/{user_id}` on the coordinator creates a deletion task with one target row per service and returns an operation ID. `GET /deletions/{operation_id}` shows each service's status and attempts.

A background worker picks up pending targets (`FOR UPDATE SKIP LOCKED`, so two workers never take the same row), calls the service's delete endpoint with a 5 second timeout, and marks the target completed on success. On failure it retries later with a growing delay (doubling, capped at 30 seconds).

Verified: with delivery stopped, the delivery target stays pending while attempts go up, then completes once delivery is back, and the shipment is gone.

Planned, following instructor guidance:
- a maximum number of attempts, after which the deletion is marked partial instead of retrying forever
- services telling the coordinator when they come back online, so queued deletions are re-sent
- a recovering service applying missed deletions before it accepts traffic

Open question: calling the coordinator's delete twice for the same user currently creates two separate operations.

## Write guards (planned)

Writes and deletes for the same user will lock that user's `user_state` row so they cannot race. Writes for a user marked `deleted` will be rejected. For shared records, the guard checks every owner, not just the primary `user_id`.

## Data sharing between services (planned)

Today shared records are inserted into delivery by hand. Planned: shop writes outgoing data to an outbox table in the same transaction as the order, a background loop sends it to delivery and marketing with retries, receivers ignore duplicates, and each received copy records where it came from (lineage).

## Out of scope

Backups, database logs, forensic erasure, caches (stretch goal), and services that don't cooperate. A service reporting a completed deletion is a status report, not proof that the data was erased.
