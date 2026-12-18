# Cascade Design Notes

This file records the design decisions behind Cascade. It describes the application on `main`.

## Overview

```
  client ── DELETE /users/{id} ──► coordinator + worker
                                        │  DELETE /users/{id} to each service
   ┌────────────────────────────────────┼───────────────┐
   ▼                      ▼                             ▼
  shop ──shop-relay──► delivery ──delivery-relay──► marketing
   │                                                    ▲
   └────────────────────shop-relay──────────────────────┘
```

Shop sends each order to delivery and to marketing. Delivery sends each new shipment on to marketing. The coordinator sends deletions to all three. Each box has its own PostgreSQL database.

## Assumptions

- The services cooperate: each one runs the deletion it is asked to run and reports honestly.
- The coordinator is trusted. No request is authenticated or authorized.
- All processes run on one Docker host and reach each other by service name.
- Every transaction runs at PostgreSQL's default isolation level, READ COMMITTED. The write guards depend on it.
- Callers choose user and record ids.

## Services and data

Each service has its own PostgreSQL database. Schemas are in `services/<name>/schema.sql`.

| Service | Table | What it holds |
|---|---|---|
| shop | `users` | user id and name |
| | `orders` | order id, primary owner (`user_id`), product, address |
| | `order_owners` | one row per owner of an order |
| | `user_state` | tombstone per user |
| | `outbox` | messages for delivery and marketing |
| delivery | `shipments` | shipment id, primary owner, order id, address |
| | `shipment_owners` | one row per owner of a shipment |
| | `user_state` | tombstone per user |
| | `processed_messages` | ids of messages already handled |
| | `lineage` | where each received shipment came from |
| | `outbox` | messages for marketing |
| marketing | `purchases` | purchase id, primary owner, order id, product, source |
| | `purchase_owners` | one row per owner of a purchase |
| | `delivery_events` | copy of each shipment: shipment id, primary owner, order id, address |
| | `delivery_event_owners` | one row per owner of a delivery event |
| | `profiles` | derived per user: purchase count and last product |
| | `user_state` | tombstone per user |
| | `processed_messages` | ids of messages already handled |
| | `lineage` | where each received purchase and delivery event came from |
| coordinator | `deletion_tasks` | one row per deletion request: operation id, user id |
| | `deletion_targets` | one row per service per request: status, attempts, next attempt, last error |

User ids are integers. A deleted user id cannot be used again, because the tombstone blocks it. Record ids are chosen by the caller and can be reused once the old record is deleted.

Marketing has no outbox and sends nothing.

## Data sharing between services

**Outbox.** When shop creates an order, the same transaction writes two outbox rows. One is a `shipment_created` message for delivery. The other is a `purchase_created` message for marketing. Both carry the order id as the record id, plus all owners. When delivery stores a new shipment, the same transaction writes a `shipment_created` message for marketing.

**Why an outbox.** The data and the message about it commit in one transaction. A crash cannot lose the message for a stored order, and a rolled-back order sends nothing. Because the message waits in a table, a receiver that is down gets it later (`scripts/test_offline.sh`).

**Relays.** `shop-relay` and `delivery-relay` each pick one pending row at a time (`FOR UPDATE SKIP LOCKED`), post it to the receiver's `/ingest` with the message id in `X-Msg-Id`, and mark it `sent` on a 2xx answer. Any other answer, or no answer, is retried after `min(30, 2^attempts)` seconds. The relays never give up on a message. A message waiting for a retry does not block the others. Sent rows stay in the outbox until a deletion removes the user from them.

**Dedupe.** `/ingest` stores the message id in `processed_messages` in the same transaction as the data. A repeated id is answered `200 {"status":"duplicate"}` and changes nothing.

**Lineage.** Each received record gets a `lineage` row: local table and id, source service, table and id, and message id.

**Ingest collision check.** Each insert into `shipments`, `purchases` or `delivery_events` uses `ON CONFLICT DO NOTHING`. If the id is already taken, ingest compares the stored row with the message:

- Shipments and delivery events: `user_id`, `order_id`, `address`.
- Purchases: `user_id`, `order_id`, `product`, `source`.

If they match, the message is treated as the same record sent again and ingest carries on as normal. If they differ, ingest logs an error and answers `409 {"status":"collision"}`. The whole transaction rolls back, including the `processed_messages` row, so nothing is stored. The relay keeps retrying. Once the old record is deleted, the message lands as its own record.

## Deletion inside one service

Shop, delivery and marketing each have `DELETE /users/{user_id}`. Each runs in one transaction. It first takes the deletion lock (see write guards), then:

**Shop**
1. For each order the user owns, the order passes to the other owner with the lowest id who is a shop user. If there is none, owner rows for ids with no shop user are dropped.
2. Removes the user's `order_owners` rows and deletes orders left with no owner.
3. Deletes the user's `users` row.
4. Removes the user from outbox rows in any status. Rows owned only by the user are deleted. Shared rows lose the user from their owners and payload.
5. Marks the user `deleted` in `user_state`.

**Delivery**
1. Locks the shipments the user owns (`SELECT ... ORDER BY shipment_id FOR UPDATE`), so a second deletion of a co-owner waits for this one (the D4 fix).
2. For each shipment the user owns, the shipment passes to the other owner with the lowest id.
3. Removes the user's `shipment_owners` rows and deletes shipments left with no owner, with their lineage rows.
4. Removes the user from outbox rows, as in shop.
5. Marks the user `deleted`.

**Marketing**
1. Does the same as delivery, including the locks, for `purchases` and for `delivery_events` and their lineage rows.
2. Deletes the user's profile.
3. Marks the user `deleted`.
4. Recomputes the profiles of the user's co-owners on shared purchases. A co-owner whose own deletion holds their lock is skipped, so this step never waits and cannot recreate that co-owner's profile.

Calling it again for the same user changes nothing and still returns 200. Calling it for a user the service has never seen still writes a tombstone. Message ids in `processed_messages` are kept. They hold no personal data.

## Multi-owner policy

Some records belong to more than one user, for example a household order.

- When one owner is deleted, their owner row is removed.
- A record is deleted only when its last owner is deleted.
- If the deleted user was the primary `user_id` of a record that is kept, the record passes to the remaining owner with the lowest id.

**Why the lowest id.** The rule needs no communication: shop, delivery and marketing each pick the same new primary owner on their own. Shop adds one condition, the owner must be a shop user, because `orders.user_id` must name one.

**Unknown co-owners.** Shop's `POST /orders` answers 404 if any co-owner has no shop `users` row, and stores nothing. The check runs after the write guard. A deleted co-owner is still answered 410. Delivery's `POST /shipments` and marketing's `POST /purchases` do not check co-owners.

**Shared fields.** A kept record keeps all its fields. A shared shipment keeps its address for the remaining owner. We treat a shared record's fields as belonging to all of its owners.

## Tombstones and write guards

Each service keeps one `user_state` row per user, with `status` (`active` or `deleted`) and `tombstoned_at`. The row is created the first time a user appears and is never removed.

The guards are on when `CASCADE_GUARDS=1`, which `compose.yaml` sets for all three services. They rely on PostgreSQL's default isolation level, READ COMMITTED.

- **Writers** (`POST /users`, `POST /orders`, `POST /shipments`, `POST /purchases`, `/ingest`) share-lock the `user_state` rows of every owner of the record, in ascending id order, until commit. If any owner is deleted, the APIs answer 410. `/ingest` answers `200 {"status":"rejected"}` and records the message id, so the relay stops sending it.
- **Deletions** take an exclusive lock on the user's `user_state` row first. A deletion waits for writes that hold the share lock. A write that starts after the deletion waits, then sees the tombstone and is refused.

**Why row locks and READ COMMITTED.** The locks cover only the users a request touches, and writers share them, so writes for the same user do not block each other. SERIALIZABLE would instead make every endpoint catch serialization failures and retry. REPEATABLE READ or SERIALIZABLE would also break the guard: a deletion's snapshot would be taken before it waits for the lock, so its DELETEs would miss rows a writer committed in the meantime. At READ COMMITTED each statement after the lock sees those rows.

## Coordinator

`DELETE /users/{user_id}` creates a deletion task with one target per service and returns an operation id. `GET /deletions/{operation_id}` shows each service's status, attempts and last error. The overall status is `completed` when every service is completed, `partial` when any is partial, and `pending` otherwise. Calling it twice for the same user creates two separate operations.

**Retries.** The worker (`coordinator-worker`) picks one pending target at a time (`FOR UPDATE SKIP LOCKED`). It calls the service's `DELETE /users/{id}` with a 5 second timeout. On success the target is `completed`. On failure it is retried after `min(2^attempts, 30)` seconds.

**Partial.** After 5 failed attempts the target becomes `partial` and the worker stops calling that service for it. With the delays above, the fifth attempt comes about 30 seconds after the first. A long outage then shows up as `partial` instead of a deletion that looks pending forever, and health checks decide when to try again.

**Automatic recovery.** Every 5 seconds the worker checks `/health` on each service that has partial targets. If the service answers 200, its partial targets go back to `pending` and are retried. `POST /services/{name}/recovered` does the same requeue on request. Nothing in this repo calls it.

**Pending list.** `GET /services/{name}/pending` lists the operations that are still `pending` or `partial` for that service, oldest first. The startup catch-up uses it.

## Startup catch-up and relay readiness

When shop, delivery or marketing starts, a background thread asks the coordinator for its pending list. It runs the local `delete_user` for each entry, retrying until each one succeeds. Then it asks once more, to pick up deletions created during the first pass. If the coordinator is unreachable, it keeps asking, with a delay that grows to 30 seconds.

Until catch-up is done, the service answers every request, including `/health`, with `503 {"status":"catching_up"}`. Catch-up does not report to the coordinator. The coordinator's own retries complete those targets once `/health` answers 200. Its repeat call is harmless, because deletion is idempotent.

Before each send, `shop-relay` and `delivery-relay` check their own service's `/health`. While it is not 200 they log `service not ready, waiting` and send nothing. So a queued message for a user whose deletion was missed is removed by catch-up before the relay can send it.

## Marketing profile lock

A profile is derived from the user's purchases. Every recompute first takes a transaction-scoped advisory lock per user: `pg_advisory_xact_lock(PROF, user_id)`, in ascending id order. `PROF` is a fixed number (`0x50524F46`, the letters "PROF") that keeps these locks apart from any other advisory lock. The locks are taken after the write guard locks. A second writer for the same user waits until the first commits, then counts its purchase too. The lock is taken in all three places that recompute profiles: `POST /purchases`, `/ingest` for `purchase_created`, and `DELETE /users/{id}` for co-owners.

## Fixes

**Profile race.** Two purchases for the same user at the same time each recomputed the profile from their own view. The later commit could write a stale `purchase_count` or `last_product`. Recomputes now run under the per-user lock above. `scripts/test_profile_race.py` runs concurrent purchases and checks every profile against the purchases. It is based on Rohan's original reproducer, `archive/repro_profile_drift.py`.

**D1: missing co-owners in shop.** Deleting a user failed with 500 on every attempt in one case: they were the primary owner of an order, and the next owner by id had no shop user row. `orders.user_id` must name a shop user. Now `POST /orders` rejects unknown co-owners with 404, and deletion passes an order only to an owner who is a shop user. `scripts/test_coowner_delete.sh` covers rejection, deleting older orders with nonexistent co-owners, passing to a real co-owner, and a deleted co-owner still getting 410.

**D3: record id collisions.** Ingest used `ON CONFLICT DO NOTHING` on the record, then added the message's owners anyway. A second user's order with an id already in use was merged into the first user's record. Their own copy was lost. When the first user was deleted, their data stayed under the second user. This happened after a direct `POST /shipments` or `POST /purchases`, and also when shop reused an order id before delivery and marketing had deleted the old one. The ingest collision check above fixes it. `python3 eval/repro-D3-D4/run.py . d3` passes all 9 D3 checks. They cover no merge, a clean deletion, and the second user keeping their own copy.

**D4: two owners deleted at once.** Each deletion removed only its own owner row and then looked for ownerless records, still seeing the other deletion's uncommitted owner row. Both saw a co-owner and neither deleted the record, so it stayed with no owners. Delivery's and marketing's `delete_user` now lock the records the user owns (`SELECT ... ORDER BY id FOR UPDATE` on `shipments`, `purchases` and `delivery_events`) before deciding ownership. The second deletion waits for the first to commit and then sees its change. `python3 eval/repro-D3-D4/run.py . d4` passes all 5 D4 checks. Shop is unchanged. When two deletions overlap there (`python3 eval/repro-D3-D4/run.py . shop`, checked at `6d64fac` and `0b55d92`), one fails with 500 and a retry removes the order.

## Known limitations

- **D3: a collision that never clears.** If the old record with the same id is never deleted, the new message stays pending and is retried about every 30 seconds, logging an error each time. It ends in two ways: when the old record's last owner is deleted, so the message lands, or when the new user is deleted, which removes the message from the outbox. It never ends if the old record passes to another co-owner, because the record then outlives the deletion.
- **D3: content match ignores owners.** A resend counts as the same record if its content fields match, even if its co-owner list differs. Its owners are then added to the existing record.
- **D1: older orders with nonexistent co-owners.** Orders stored before the fix can name a co-owner with no shop user. Shop deletes such an order. Delivery and marketing keep their copies under a user id that belongs to nobody, so no deletion request will ever remove them.
- **D5: a message with a deleted owner is dropped whole.** If any owner of a shared record is already deleted, `/ingest` rejects the message for all owners, so a surviving co-owner does not get the copy.
- **Shared fields.** Fields on a shared record, such as a shipment's address, stay with the remaining owner.
- **D6: startup needs the coordinator.** A service that starts while the coordinator is unreachable answers 503 until the coordinator answers.
- **Concurrency.** Races are tested for the cases in `scripts/` and in the evaluation. That does not prove every possible interleaving is safe.
- **No cache, no authentication.** The proposal's Redis cache of per-user results in marketing, and cache cleanup, are not built. No request is authenticated or authorized.
- **Out of scope.** Backups, database logs, forensic erasure, caches, and services that don't cooperate. A service reporting a completed deletion is a status report, not proof that the data was erased.
