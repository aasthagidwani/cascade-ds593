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

All committed results use the application at `056393f` (`main`, 2026-11-16).

| Mode | Application | Retry limit | Write guards |
|---|---|---|---|
| main | `056393f` unmodified | 5, then `partial` | none |
| A | + reference patch | 1 (one-shot) | off |
| B | + reference patch | unlimited, backoff capped at 30 s | off |
| C | + reference patch | unlimited, backoff capped at 30 s | on |
| final | any later commit, unmodified, with its own coordinator worker | the application's | on |

`overlay/cascade.patch` holds the cleanup coverage (A, B, C alike) and the write guards (C only).
It is an **evaluation reference implementation**. Report A/B/C results as such; they are not
measurements of the team's released system.

Differences from a plain deployment, in all modes: each service runs under `runtime/supervisor.py`
(crash/hang injection) with one added crash-after-commit hook; each relay runs 10 processes because
`relay.py` sends one message per second per process. Modes main, A, B and C use
`runtime/run_worker.py`, which calls the coordinator's `process_one` with the retry limit above.

Hardware: one laptop, Intel Core Ultra 9 285H, 31 GiB RAM, Windows 11 Home; Docker Desktop (engine
29.9.3) with 16 CPUs and 15 GiB; load generator, services and databases all on that machine.

## Validating the final application

The team integrated the reference patch on branch `khush-final`. At commit `7537357` the shop,
delivery and marketing `main.py` files are byte-identical to `056393f` + patch, and schemas and
relays are unchanged. What differs from mode C is the coordinator: 5 attempts, then `partial`, then
automatic requeue once the service is healthy (mode C retries without limit).

Once the final application is merged:

```powershell
git fetch origin
git diff 056393f origin/main --stat -- services compose.yaml   # what changed since the measurements
.\eval\prepare.ps1 -Final origin/main
.\eval\run.ps1 final up
.\eval\run.ps1 final exec pytest -q -p no:cacheprovider tests
.\eval\run.ps1 final exec python -m harness.rq1 5
.\eval\run.ps1 final exec python -m harness.rq2 5
.\eval\run.ps1 final exec python -m harness.report
.\eval\run.ps1 final down
```

`final` results are written next to the others as `rq1_final.json` / `rq2_final.json`, with the
measured commit in `results/FINAL_REF`. Compare them with mode C. Notes in `SUMMARY.md` about how
and when the runs were made refer to the main, A, B and C runs only. `FINAL_REF` records the last
`prepare`, so after preparing another commit run `down`, then `up` (which also recreates the
databases), and repeat both experiments.

Rerun request cost (`rq3`) only if the request or delete path of a service changed; to compare
fairly, run `final` and C alternately on an otherwise idle machine. Branch `pasta` at `64685d7`
does change it (a readiness check on every request, startup catch-up of missed deletions, relays
that wait for readiness), so if that lands, rerun `rq3` as well as `rq1` and `rq2`.

The storage table has no run for 10000 users with 5 records: that run was stopped before it
finished. `harness.storage` measures all four sizes from the start and overwrites
`results/rq3tomb_C.json`; the fourth size is by far the slowest and its duration is not known.

## Limitations

- Shared records, authentication and a Redis cache are not covered.
- Cleanup is judged on live tables and application queues, not backups or database logs.
- One machine; no network partitions; databases are never crashed.
- Application issues found by the evaluation, present in mode C and at `7537357`
  (`harness.known_issues` reproduces both):
  - Deleting a user returns 500 on every attempt if they are the primary owner of a shop order and
    the co-owner with the lowest id among the others has no user row.
  - Marketing `recompute_profile` loses concurrent updates: after concurrent purchases for one user,
    `purchase_count` can be far below the number accepted, with no deletion involved. This is the
    likely cause of the profile-drift trials in B and C.
