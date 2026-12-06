# Cascade evaluation

Runs against a pinned copy of the team application (`main` @ 056393f); `services/` and the team's
`compose.yaml` are never modified. Needs Docker Desktop. Synthetic data only.

```powershell
.\eval\prepare.ps1                                   # once, or with -Ref <commit> for newer team code
.\eval\run.ps1 C up                                  # modes: main, A, B, C
.\eval\run.ps1 C exec pytest -q -p no:cacheprovider tests
.\eval\run.ps1 C exec python -m harness.demo
.\eval\run.ps1 C exec python -m harness.rq1 5        # correctness, 5 seeds
.\eval\run.ps1 C exec python -m harness.rq2 5        # faults, 5 seeds
.\eval\run.ps1 C exec python -m harness.rq3 0        # request cost, repetition 0 (nothing else busy)
.\eval\run.ps1 C exec python -m harness.rq3 0 --deletions-only   # deletion cost and metadata size
.\eval\run.ps1 C exec python -m harness.report       # results\SUMMARY.md and plots
.\eval\run.ps1 C down
```

Committed results were measured on one laptop: Intel Core Ultra 9 285H, 31 GiB RAM, Windows 11
Home; Docker Desktop (engine 29.9.3) with 16 CPUs and 15 GiB; load generator, services and
databases all on that machine.

| Mode | Application | Retry limit | Write guards |
|---|---|---|---|
| main | team code unmodified | 5, then `partial` | none |
| A | + cleanup coverage | 1 (one-shot) | off |
| B | + cleanup coverage | unlimited, backoff capped at 30 s | off |
| C | + cleanup coverage | unlimited, backoff capped at 30 s | on |

`overlay/cascade.patch` holds the cleanup coverage (A, B, C alike) and the write guards (C only).
It is an **evaluation reference implementation**, not team-integrated code, and results for A/B/C
must be reported as such until the team adopts it or supplies its own.

Differences from a plain deployment, in all modes: each service runs under `runtime/supervisor.py`
(crash/hang injection) with one added crash-after-commit hook; each relay runs 10 processes because
`relay.py` sends one message per second per process.

Not covered: Redis cache (not built), authentication, shared records (outside proposal scope).
Delete-time cleanup is judged on live tables and application queues, not backups or database logs.
