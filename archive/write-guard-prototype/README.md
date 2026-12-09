# Write-guard prototype (archived, not part of the application)

Rohan's November prototype of a shared library for the services: per-user lifecycle status and write
guards (`lifecycle`), a transactional outbox (`outbox`), an idempotent inbox with lineage (`inbox`) and a
relay (`relay`), with the locking rules in [lifecycle-contract.md](lifecycle-contract.md).

The services never imported it. The guards in `services/` are built into each service instead: they
started from the evaluation reference patch (`eval/overlay/cascade.patch`, measured as mode C), which the
team adopted (at `7537357` the three services' `main.py` equal `056393f` plus that patch) and extended
before the measured `final` commit `0b55d92`. This directory is kept as a record of the development process. Nothing
outside it depends on it.

| Path | What |
|---|---|
| `common/cascade_common/` | the library and its SQL |
| `tests/` | pytest tests against a throwaway PostgreSQL |
| `compose.yaml` | test database and test runner (project `cascade-prototype`, no host ports) |
| `lifecycle-contract.md` | the guard contract offered to the services |

Run the tests from the repository root:

```bash
docker compose -f archive/write-guard-prototype/compose.yaml run --rm tests
docker compose -f archive/write-guard-prototype/compose.yaml down -v
```
