# Cascade evaluation

Workload generator, independent database verifier, fault injection, baselines, experiments and
results. Everything runs in its own Docker stacks from a snapshot of the application taken with
`git archive`; nothing under `services/` and nothing in the team's `compose.yaml` is modified.
Needs Docker Desktop, Windows PowerShell and a full (not shallow) clone. Synthetic data only.

| Part | Where |
|---|---|
| Workload and expected-record inventory | `harness/workload.py` |
| Verifier (reads every table directly) | `harness/verifier.py` |
| Fault injection | `runtime/`, `harness/rq2.py`; paused and late writes in `harness/rq1.py` |
| Experiments | `harness/rq1.py`, `rq2.py`, `rq3.py`, `storage.py` |
| Reference implementation (cleanup coverage + write guards) | `overlay/cascade.patch` |
| Raw results, tables, plots | `results/` ([SUMMARY.md](results/SUMMARY.md)) |

## Run

From the repository root:

```powershell
.\eval\prepare.ps1                                   # once: snapshot of the measured version, 056393f
.\eval\run.ps1 C up                                  # modes: main, A, B, C, final
.\eval\run.ps1 C exec pytest -q -p no:cacheprovider tests
.\eval\run.ps1 C exec python -m harness.demo
.\eval\run.ps1 C exec python -m harness.rq1 5        # correctness, 5 seeds
.\eval\run.ps1 C exec python -m harness.rq2 5        # faults, 5 seeds
.\eval\run.ps1 C exec python -m harness.rq3 0        # request cost, repetition 0 (nothing else busy)
.\eval\run.ps1 C exec python -m harness.rq3 0 --deletions-only   # deletion cost
.\eval\run.ps1 C exec python -m harness.storage      # storage left after deleting every user
.\eval\run.ps1 C exec python -m harness.report       # results\SUMMARY.md and plots, from the raw JSON
.\eval\run.ps1 C down
```

Full experiment runs **overwrite** the committed files in `results/`; compare with `git diff` and
restore with `git restore eval/results`. To spot-check without writing anything, name scenarios or
faults: `harness.rq1 1 quiet late_api_write`, `harness.rq2 1 outage_60s`.

## What was measured

Results for the modes main, A, B and C use the application at `056393f` (2026-11-16) and were measured in
November (`rq1_*`, `rq2_*`, `rq3_*`, `rq3del_*`, `rq3tomb_C`). Mode `final` is the integrated application at
`0b55d92` (`main` after PRs 1-8, 2026-12-09), measured on 2026-12-09: `rq1_final.json`, `rq2_final.json`,
`rq3tomb_final.json` and the paired cost run in `results/paired/`. `results/FINAL_REF` names the commit that
`rq1_final` and `rq2_final` were measured on. The November files were not rerun or overwritten.

**Cleanup after the measured version.** The refactored application commit is `44a4251` (`main` after PR 10; the submission is identified by a Git tag). That refactor changes
`services/` after `0b55d92` with no intended behavior change: dead code removed (an unused query in shop's delete, an unused import, a migration nothing applies), the
relays' three retry updates merged into one helper with the same SQL, and the list endpoints (`GET /orders`,
`/shipments`, `/purchases`, which no experiment calls) reading owners in one query. No path the experiments drive
changed except one fewer unlocked `SELECT` in shop's delete, so the committed correctness results still describe the released
behavior. Performance figures (RQ3, storage, the paired run) apply to the measured commits only: the refactored
version was not benchmarked again. Checks on the refactored code, recorded before it was merged (not re-run since): `run_all.sh` 151 PASS
(`results/regression_suite_cleanup.txt`), D3/D4 repro 14/14 and `run.py . shop` all pass, harness tests 15 passed,
and one seed of RQ1 (24/24) and RQ2 (90/90) with no residue, stale writes or collateral, run in a temporary copy
(not written to `results/`).

| Mode | Application | Retry limit | Write guards |
|---|---|---|---|
| main | `056393f` unmodified | 5, then `partial` | none |
| A | + reference patch | 1 (one-shot) | off |
| B | + reference patch | unlimited, backoff capped at 30 s | off |
| C | + reference patch | unlimited, backoff capped at 30 s | on |
| final | `0b55d92`, unmodified, with its own coordinator worker | 5, then `partial`, requeued when healthy | on |

`overlay/cascade.patch` holds the cleanup coverage (A, B, C alike) and the write guards (C only).
It is an **evaluation reference implementation**. Report A/B/C results as such; they are not
measurements of the team's released system.

Differences from a plain deployment, in all modes: each service runs under `runtime/supervisor.py`
(crash/hang injection) with one added crash-after-commit hook; each relay runs 10 processes because
`relay.py` sends one message per second per process. Modes main, A, B and C use
`runtime/run_worker.py`, which calls the coordinator's `process_one` with the retry limit above.

Hardware: one laptop, Intel Core Ultra 9 285H, 31 GiB RAM, Windows 11 Home; Docker Desktop (engine
29.9.3) with 16 CPUs and 15 GiB; load generator, services and databases all on that machine.

## Final application

The team integrated the reference patch on `khush-final`; at `7537357` the shop, delivery and marketing
`main.py` files were byte-identical to `056393f` + patch. Since then `main` also has the startup catch-up and
readiness gate (`pasta`), the D1 fix (unknown co-owners answer 404), the D3 fix (ingest collision check, 409),
the D4 fix (row locks on shared records in delivery and marketing), and pinned dependency versions. The
coordinator differs from mode C: 5 attempts, then `partial`, then automatic requeue once the service is
healthy (C retries without limit).

To measure another commit:

```powershell
git diff 056393f <ref> --stat -- services compose.yaml        # what changed since the November measurements
.\eval\prepare.ps1 -Final <ref>
.\eval\run.ps1 final up
.\eval\run.ps1 final exec pytest -q -p no:cacheprovider tests
.\eval\run.ps1 final exec python -m harness.rq1 5
.\eval\run.ps1 final exec python -m harness.rq2 5
.\eval\run.ps1 final exec python -m harness.report
.\eval\run.ps1 final down
```

`rq1_final.json` / `rq2_final.json` are written next to the others and `results/FINAL_REF` records the last
`prepare`. After preparing another commit run `down`, then `up` (which also recreates the databases).

**Request and deletion cost of the final application** (`results/paired/`). Compare `final` with C only in a
paired run, because the November C files were measured under other conditions and library versions. In a
**throwaway clone** (the commands below overwrite `rq3_C_*.json` and `rq3del_C_*.json` in the clone's `results/`;
do not run them in this checkout), after `prepare.ps1 -Final <ref>` copy the final application's four
`requirements.txt` files over those in `eval/.build/cascade/services/*/` so both modes use the same library
versions, then for repetitions 0-4, alternating which mode goes first:

```powershell
.\eval\run.ps1 <final|C> up
.\eval\run.ps1 <final|C> exec python -m harness.rq3 <n>
.\eval\run.ps1 <final|C> exec python -m harness.rq3 <n> --deletions-only
.\eval\run.ps1 <final|C> down
```

`results/paired/` and `rq3tomb_final.json` were produced in a throwaway clone prepared from `0b55d92`, with both modes on the
final application's pinned library versions, alternating modes within each repetition (the JSON files do not record this).
`results/paired-unmatched-versions/` holds an earlier paired run in which C was built with uvicorn 0.55.0 and
final with 0.56.0 (the pins in `main`). It is kept as raw data only; its differences are similar to the matched
run's, so the library versions do not explain the cost. `rq2_final.json` was measured with no other
experiment running; `rq1_final.json` overlapped the start of the D3/D4 reproduction (correctness only).

Copy the `rq3_final_*`, `rq3_C_*`, `rq3del_final_*` and `rq3del_C_*` files into `results/paired/`;
`harness.report` adds a "Final application against mode C" section from them. `harness.storage` measures all
four sizes (about 50 minutes for `final` on the test machine) and writes `rq3tomb_final.json`.

## Limitations

- Authentication and a Redis cache are not built, so they are not covered. Shared records (several owners) are
  covered by the D3/D4 reproduction package and by `harness.known_issues`, not by RQ1-RQ3 workloads, which use
  single-owner records.
- Cleanup is judged on live tables and application queues, not backups or database logs.
- One machine; no network partitions; databases are never crashed.
- RQ1 and RQ2 for `final` ran on the evaluation stack, not on the team's `compose.yaml` (10 relay processes per
  relay instead of one, a process supervisor for fault injection).
- `harness.known_issues` reproduces two issues present in mode C and at `7537357`: deletion returned 500 forever
  for a primary owner whose lowest-id co-owner had no user row, and marketing `recompute_profile` lost
  concurrent updates. The first is fixed in `0b55d92` (D1: such orders are rejected with 404 at creation); the
  second was fixed by a per-user profile lock. This script was not rerun against `final`.

## Proposal items not built, and deviations

- Not built: the Redis cache of per-user results in marketing, reading and filling it under the user-state lock,
  and acknowledging a deletion only after the cache is clean (so the verifier has no cache to check);
  authentication and authorization (assumed); expiration (a stretch goal). Lineage covers received copies only,
  not derived profiles or direct API writes.
- Shared records were built although the proposal put them out of scope; they are tested by scripts and the
  reproduction package, not by the RQ workloads.
- RQ1-RQ3 compare the pre-integration application with a reference patch (A, B, C), because the guards did not
  exist in `main` when measured; they are not measurements of the released system. The released system is
  measured as `final`. No K9db-style baseline was built; the proposal asks for A/B/C only.
- The request cost is not isolated: `final` is 1-4 ms slower per request at saturation and 7-16%
  lower in throughput than C (`results/SUMMARY.md`, paired run), including on reads, which no guard touches.
  The cause is not isolated; the readiness gate that runs on every request (`@app.middleware("http")` in each
  service) is the likely one.
- Storage left after deletion was measured for all four sizes for `final`; mode C lacks 10000 users x 5 records.
