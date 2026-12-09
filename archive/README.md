# Archive

Historical research code, kept as a record of the development process. None of it is part of the
application in `services/`, the regression suite in `scripts/` or the evaluation in `eval/`, and nothing
outside this directory depends on it.

| Path | What | Superseded by |
|---|---|---|
| [write-guard-prototype/](write-guard-prototype/README.md) | Rohan's shared-library prototype of write guards, outbox, inbox and relay, with its own tests | guards built into each service |
| `repro_profile_drift.py` | Rohan's original reproducer of the marketing profile lost update (exit 1 = drift found) | `scripts/test_profile_race.py`, the regression test built from it |
