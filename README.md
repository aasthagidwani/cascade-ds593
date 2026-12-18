# Cascade

Reliable data deletion across cooperating microservices.

DS 593: Privacy-Conscious Computer Systems, Boston University, Fall 2026
Aastha Gidwani, Khushbu Lalchandani, Rohan Banerjee

## What this is

When you delete your account on an app, the app usually deletes its own copy of your data. But it may have already sent your address to a delivery service and your purchase history to a marketing service. Those copies stick around unless something tells those services to delete them too. That has to keep working when services are offline, crash, or receive late messages.

Cascade is a small system that makes account deletion stick across three services:

- **shop**: users and orders, including product and address
- **delivery**: shipments copied from shop orders
- **marketing**: purchase copies, delivery events and a derived profile per user

We are asking: **how reliably can we delete a user's data across cooperating services, and what does that reliability cost in performance?**

We did not build a new distributed protocol, and we do not claim legal compliance. We tested how well existing techniques work together when things fail.

## How it works

Each service has its own PostgreSQL database. A fourth service, the coordinator, runs deletions. [docs/DESIGN.md](docs/DESIGN.md) has the details.

- **Outbox and relays.** When shop stores an order, it writes one outgoing message for delivery and one for marketing in the same transaction. A relay process sends them to the receiver's `/ingest` endpoint and retries until it gets a 2xx answer. Delivery forwards each new shipment to marketing the same way.
- **Dedupe and lineage.** Every message has an id. A receiver stores the ids it has handled and answers `duplicate` to a repeat. Every received copy gets a lineage row saying where it came from.
- **Ingest collision check.** If a message's record id is already taken by a record with different content, the receiver stores nothing and answers 409. The relay keeps retrying until the old record is deleted, then the message lands as its own record.
- **Ownership.** Every record has one or more owners in an owner table. Deleting a user removes them as owner. A record is deleted when its last owner is gone. Otherwise it passes to the remaining owner with the lowest id.
- **Unknown co-owners.** Shop rejects an order with 404 if a co-owner is not a shop user.
- **Tombstones.** Each service keeps a `user_state` row per user. Deletion marks it `deleted`, and the row is never removed.
- **Write guards.** Every write share-locks the `user_state` rows of all the record's owners. A deletion takes an exclusive lock on the user's row. So a write and a deletion for the same user cannot interleave. A write for a deleted owner is refused: 410 from the APIs, `rejected` from `/ingest`.
- **Coordinator.** It stores each deletion request and calls `DELETE /users/{id}` on each service. It retries with a growing delay. After 5 failed attempts it marks that service `partial`. Every 5 seconds it checks the health of services with partial deletions and requeues them once the service answers.
- **Startup catch-up.** On start, shop, delivery and marketing ask the coordinator which deletions they missed and apply them. Until that is done they answer 503 `{"status":"catching_up"}` to every request. The relays send nothing while their own service is not ready.
- **Profile lock.** Marketing recomputes a user's profile under a per-user lock, so concurrent purchases cannot overwrite it with stale counts.

## Evaluation

The evaluation in [eval/](eval/) has a workload generator, a verifier that reads every database directly, and fault injection. It asks:

1. Does deletion finish correctly, and can data come back?
2. What happens when services fail (outages, timeouts, duplicates, crashes)?
3. What does it cost in throughput, latency and storage?

The results compare the application at `056393f` with three versions of an evaluation reference patch: one-shot deletion (A), unlimited retries (B), and retries with write guards (C). They also measure the final application (`final`, commit `0b55d92`): 120 of 120 deletions completed in the correctness scenarios and 450 of 450 under faults, with no rows left behind. At saturation it handles 7 to 16 percent fewer requests per second than C and is 1 to 4 ms slower at the median. At 25 to 100 requests per second the difference is under 1 ms.

After the measurements, commit `44a4251` cleaned up the services without changing their behavior. Its correctness was checked again, but its performance was not measured again. [eval/README.md](eval/README.md) explains the modes, what was checked on which commit, and what the evaluation does not cover. Results are in [eval/results/SUMMARY.md](eval/results/SUMMARY.md).

## Stack

Python 3.12, FastAPI, psycopg, httpx, PostgreSQL 16, Docker Compose, pytest. Synthetic data only.

The service images install pinned versions from `services/*/requirements.txt`: fastapi 0.165.2, uvicorn 0.56.0, psycopg 3.3.9, httpx 0.29.0. The final-application results used these versions. The November results (modes main, A, B, C) were built before the versions were pinned. The base images `python:3.12-slim` and `postgres:16` are tags, not digests, so a later rebuild can pull newer patch releases.

## Scope

**In scope:** PostgreSQL tables in each service, including outbox rows. Records owned by one or more users.

**Out of scope:** backups, database logs, forensic erasure, caches, services that don't cooperate. A service's acknowledgment is a status report, not proof of erasure.

## Repo layout

Three parts: the **application** (`services/`, `compose.yaml`, regression tests in `scripts/`), the **evaluation framework** (`eval/`) and **archived research code** (`archive/`).

```
services/       shop, delivery, marketing, coordinator: code, schema and Dockerfile each
scripts/        regression tests, run_all.sh and lib.sh (shared shell helpers)
eval/           evaluation harness, experiments, results, and the D3/D4 repro package
docs/           design notes
archive/        historical research code (write-guard prototype, original profile-race reproducer); not used by the application
compose.yaml    the full stack
```

## Running it

Requires Docker with Compose v2, and ports 8000 to 8003 free on 127.0.0.1. From the repo root:

```bash
docker compose up -d --build
docker compose down -v      # stop and remove the data
```

The services answer 503 for a few seconds after start while they catch up with the coordinator. Wait until `curl -s 127.0.0.1:8000/health` returns `"status":"running"`.

| Service | Port | Main endpoints |
|---|---|---|
| shop | 8000 | `POST /users`, `GET /users`, `POST /orders`, `GET /orders`, `GET /orders/{id}` |
| delivery | 8001 | `POST /shipments`, `GET /shipments`, `GET /shipments/{id}`, `POST /ingest` |
| coordinator | 8002 | `DELETE /users/{id}`, `GET /deletions/{operation_id}`, `GET /services/{name}/pending`, `POST /services/{name}/recovered` |
| marketing | 8003 | `POST /purchases`, `GET /purchases`, `GET /purchases/{id}`, `GET /users/{id}/profile`, `POST /ingest` |

Every service also has `GET /health`. Shop, delivery and marketing have `GET /users/{id}/state` and `DELETE /users/{id}`. To delete a user everywhere, call the coordinator's `DELETE /users/{id}`.

### Example: delete a user everywhere

```bash
curl -s -X POST 127.0.0.1:8000/users -H 'Content-Type: application/json' \
  -d '{"user_id": 42, "name": "Ada"}'
curl -s -X POST 127.0.0.1:8000/orders -H 'Content-Type: application/json' \
  -d '{"order_id": 4200, "user_id": 42, "product": "lamp", "address": "1 Example St"}'
sleep 3                                       # the relays copy the order to delivery and marketing
curl -s 127.0.0.1:8001/shipments/4200         # delivery's copy
curl -s 127.0.0.1:8003/users/42/profile       # marketing's derived profile

curl -s -X DELETE 127.0.0.1:8002/users/42     # returns an operation_id
curl -s 127.0.0.1:8002/deletions/<operation_id>   # repeat until "status":"completed"

curl -s 127.0.0.1:8000/orders/4200            # 404 in every service from now on
curl -s 127.0.0.1:8001/shipments/4200
curl -s 127.0.0.1:8003/users/42/profile
curl -s 127.0.0.1:8001/users/42/state         # the tombstone: "status":"deleted"
```

## Running the tests

From the repo root:

```bash
COMPOSE_PROJECT_NAME=cascade-guard-test-local ./scripts/run_all.sh
```

The suite deletes its stack's volumes, so it refuses to run unless the project name starts with `cascade-guard-test-`. That keeps it away from your normal stack. Stop any other Cascade stack first, because the suite uses the same ports.

It needs Docker, bash, curl and python3 on the host. The Python scripts use the standard library only. A full run takes 7 to 13 minutes. `.gitattributes` checks the shell scripts out with LF line endings, so on Windows it also runs from Git Bash.

Passing runs, with all 151 checks, are recorded for the final application code (`45c3bd9`, macOS: `eval/results/regression_suite_45c3bd9.txt`; later commits change only documentation and results) and for the measured commit (`0b55d92`, Windows: `eval/results/regression_suite_0b55d92.txt`).

It starts the stack from a clean slate and runs these in order. Each check prints `PASS` or `FAIL`, and the suite stops at the first failure.

| Script | What it checks |
|---|---|
| `smoke.sh` | A user and an order are created, and the order reaches marketing. |
| `test_sharing.sh` | A two-owner order reaches delivery and marketing with both owners and lineage. A repeated message id is answered `duplicate` and stored once. |
| `test_offline.sh` | With delivery stopped, shop's message stays pending and is retried. When delivery returns, the shipment arrives and the event reaches marketing. |
| `test_purge.sh` | Deleting a user while their messages are still pending removes the messages, so nothing reaches delivery or marketing. |
| `test_delete.sh` | A coordinated deletion keeps a shared record for the co-owner, deletes sole-owned records and their lineage, and leaves tombstones in all three services. |
| `test_concurrency.py` | A write and a deletion for the same user in shop: whichever starts second waits, and no rows remain. |
| `test_write_guards.py` | A deleted user cannot be recreated, place an order or be a co-owner. Replayed messages are rejected by delivery and marketing. Another user's data is kept. |
| `test_recovery.py` | With delivery down, a deletion goes `partial` after five attempts and shows in the pending list. When delivery returns, it completes on its own. |
| `test_backlog.py` | The same as `test_recovery.py` with ten deletions at once. |
| `test_catchup.sh` | Delivery applies a deletion it missed before it serves requests. While it is catching up, `/health` answers 503 and its relay holds messages. |
| `test_profile_race.py` | Concurrent purchases for the same user leave a profile that matches their purchases. |
| `test_coowner_delete.sh` | An order with an unknown co-owner is rejected with 404. Older orders with nonexistent co-owners can still be deleted and pass to a real co-owner. A deleted co-owner is still rejected with 410. |

The D3 and D4 checks from Rohan's audit run in their own stack:

```bash
python3 eval/repro-D3-D4/run.py .        # add d3 or d4 to run one of them
python3 eval/repro-D3-D4/run.py . shop   # D1, D2 and the shop variant of D4
```

All 14 D3 and D4 checks and the shop checks pass on the same code, `45c3bd9` (`eval/repro-D3-D4/output/rerun-check-45c3bd9.txt`, `rerun-shop-45c3bd9.txt`). If a run stops with `timed out waiting for shop health`, the harness timed out while restarting the stack; run it again. See [eval/repro-D3-D4/README.md](eval/repro-D3-D4/README.md).

The experiments (RQ1 to RQ3 and storage) need Docker Desktop and Windows PowerShell, because they run through `eval/prepare.ps1` and `eval/run.ps1`. They have been run on Windows only. See [eval/README.md](eval/README.md).

The archived prototype has its own tests; see [archive/write-guard-prototype/README.md](archive/write-guard-prototype/README.md).

## Contributions

- **Aastha Gidwani:** the shop, delivery and marketing services and their schemas; ownership and the multi-owner policy; the outbox, relays, dedupe and lineage; startup catch-up and relay readiness; the fixes for the profile race, D1 (unknown co-owners) and D3 (record id collisions).
- **Khushbu Lalchandani:** the coordinator and its worker; retries, partial status and automatic recovery; integrating the write guards into the services; the fix for D4 (two owners deleted at once).
- **Rohan Banerjee:** the evaluation framework and experiments; the write-guard prototype (now in `archive/`); finding the profile race and D1 to D4; the final cleanup of dead code, list queries and shared test helpers.

## Known limitations

D1 to D6 are the issue numbers from Rohan's audit of the application.

- Not built: the Redis cache proposed for marketing (and its cleanup), authentication and authorization, expiration.
- Shared (multi-owner) records were built although the proposal put them out of scope. They are tested by scripts and the D3/D4 checks, not by the evaluation workloads.
- A message that names a deleted owner is rejected for every owner, so a surviving co-owner does not get the copy (D5).
- A service that starts while the coordinator is unreachable answers 503 until the coordinator answers (D6).
- The final application is slower than the reference patch under load (see Evaluation). The refactored version (`44a4251`) was not benchmarked.
- No K9db-style baseline was built; the experiments compare A, B and C (see [eval/README.md](eval/README.md)).
- [docs/DESIGN.md](docs/DESIGN.md) and [eval/README.md](eval/README.md) list the rest.

## Related work

- K. Cohn-Gordon et al. DELF: Safeguarding Deletion Correctness in Online Social Networks. USENIX Security, 2020.
- K. Dak Albab et al. K9db: Privacy-Compliant Storage For Web Applications By Construction. OSDI, 2023.
- K. Dak Albab et al. Sesame: Practical End-to-End Privacy Compliance with Policy Containers and Privacy Regions. SOSP, 2024.
