# cascade-ds593
# Cascade

Reliable data deletion across cooperating microservices.

DS 593: Privacy-Conscious Computer Systems, Boston University, Fall 2026
Aastha Gidwani, Khushbu Lalchandani, Rohan Banerjee

## What this is

When you delete your account on an app, the app usually deletes its own copy of your data. But it may have already sent your address to a delivery service and your purchase history to a marketing service. Those copies stick around unless something tells those services to delete them too, and that "something" has to survive services being offline, crashes and late messages.

Cascade is a small system that makes account deletion stick across three services:

- **shop**: users, orders, addresses
- **delivery**: shipments built from shop data
- **marketing**: purchase history copies and derived user profiles

We are asking: **how reliably can we delete a user's data across cooperating services, and what does that reliability cost in performance?**

We are not building a new distributed protocol or claiming legal compliance. We are testing how well existing techniques work together when things fail.

## How it works

- **Coordinator.** Saves each deletion request in Postgres and tracks every service's progress. It retries with exponential backoff up to a limit, then marks the deletion as partial and reports it.
- **Online recovery.** When a service comes back, it tells the coordinator and gets its queued deletions. A background sweep catches anything missed. A recovering service applies pending deletions before it accepts traffic.
- **Tombstones.** A small "this user is deleted" marker in each service, so late or duplicate messages get rejected instead of recreating data.
- **Write guards.** Writes and deletes for the same user lock the same row, so they can't race.
- **Transactional outbox.** Outgoing data is saved in the same transaction as the local write, so nothing is lost or sent twice.
- **Ownership and lineage.** Every record has an owner (or owners) and a record of where each copy came from.

## Evaluation

An independent verifier reads every database directly (it never trusts the services) and checks for leftover data, data that comes back after deletion, and damage to other users' data.

We compare four modes:

| Mode | What it does |
|---|---|
| `naive` | One-shot delete calls, no retries |
| `k9db_adhoc` | Each service deletes its own data correctly, but coordination between services is ad hoc |
| `cascade_no_guards` | Durable coordinator and retries, no write guards |
| `cascade` | Full system |

Questions:
1. Does deletion finish correctly, and can data come back?
2. What happens when services fail (outages, timeouts, duplicates, crashes)?
3. What does it cost in throughput, latency and storage?

## Stack

Python 3.12, FastAPI, PostgreSQL 16, Docker Compose, pytest, Alembic, Toxiproxy for fault injection. Synthetic data only.

## Scope

**In scope:** Postgres tables in each service, including outbox rows. Records owned by one or more users.

**Out of scope:** backups, database logs, forensic erasure, untrusted services. A service's acknowledgment is a status report, not proof of erasure.

**Stretch goals:** Redis cache cleanup, automatic expiration using lineage.

## Repo layout (planned)

```
services/       shop, delivery, marketing, coordinator
common/         shared ids, config, logging
workload/       traffic generator and seeding
verifier/       independent checker (reads DBs directly)
faults/         fault injection
experiments/    scenario runner, analysis, plots
docs/           design, per-phase notes, results
PROMPTS.md      phase-by-phase build plan
```

## Getting started

Requires Docker Desktop and Python 3.12.

```
git clone <repo-url>
cd cascade
make up       # start all services
make smoke    # check everything is healthy
make test     # run tests
make down     # stop
```

(Commands are available once Phase 0 is in.)

## Running the tests

From the project root, run the full clean-start regression suite:

```bash
./scripts/run_all.sh
```

The runner starts the stack once from a clean slate, then executes the scenarios in order:

- `smoke.sh`
- `test_sharing.sh`
- `test_offline.sh`
- `test_purge.sh`
- `test_delete.sh`

Each script prints `PASS` or `FAIL` for every check and exits nonzero on the first failure.

## Status

| Phase | What | Status |
|---|---|---|
| 0 | Scaffold, Docker Compose, smoke test | not started |
| 1 | Schemas, ownership and lineage | not started |
| 2 | Sharing via transactional outbox | not started |
| 3 | Workload generator and verifier | not started |
| 4 | Baselines (naive, k9db_adhoc) | not started |
| 5 | Coordinator, retries, partial status | not started |
| 6 | Write guards and tombstones | not started |
| 7 | Fault injection | not started |
| 8 | Experiments and plots | not started |
| 9 | Stretch goals | optional |
| 10 | Demo and report | not started |

## Related work

- K. Cohn-Gordon et al. DELF: Safeguarding Deletion Correctness in Online Social Networks. USENIX Security, 2020.
- K. Dak Albab et al. K9db: Privacy-Compliant Storage For Web Applications By Construction. OSDI, 2023.
- K. Dak Albab et al. Sesame: Practical End-to-End Privacy Compliance with Policy Containers and Privacy Regions. SOSP, 2024.
