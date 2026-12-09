# Cascade D3 and D4 reproductions

Reproduced on `main` at `6d64fac5305cc82e74887026ad4e93f07a8c7b88`. Synthetic data only.

## Run

Needs Docker running, Python 3, and a checkout that has `eval/` and `services/`. Run from this folder
(tested on Windows only; use `python3` if that is your command):

```
python run.py <path-to-your-checkout>
```

It tests the files as they are in the checkout, uncommitted edits included, and does not modify them.
**Today: 14 checks fail, exit 1. Fixed: `all checks passed`, exit 0.**
Add `d3` or `d4` to run only one of the two.

The audit's original scripts, unchanged (they only print, and `audit_probe.py` also runs D1/D2):

```
python run.py <path-to-your-checkout> original
```

| File | What it is |
|---|---|
| `probes/audit_probe.py` | original D4 probe |
| `probes/audit_probe2.py` | original D3 probe (shipment case) |
| `probes/check.py` | PASS/FAIL checks built on those two |
| `output/original-audit-output.txt` | what the audit observed |
| `output/rerun-*.txt` | today's output on a clean `6d64fac`, including the control and shop runs |

## Expected and actual

| | Expected | Actual |
|---|---|---|
| **D3** user 1 has record 7; user 2's shop order 7 is forwarded | records stay separate | user 2 is added as an owner of user 1's record |
| ... then user 1 is deleted | none of user 1's data remains | deletion says `completed`; user 1's address or product remains under `user_id=2`; a merged product also shows in user 2's marketing profile |
| ... user 2's own data | stored | silently dropped |
| **D4** both owners of a record are deleted at once | record is removed | both calls return 200; the record stays with no owners |

D3 happens with a direct `POST /shipments` or `POST /purchases` first, **and also with no direct write**:
shop has deleted user 1, delivery and marketing have not yet, and order ID 7 is used again.
Cause: ingest does `ON CONFLICT (...) DO NOTHING` on the record, then adds the message's owners anyway.

D4 cause: each deletion removes only its own owner row, then looks for ownerless records while still
seeing the other's uncommitted row. It needs two deletions in flight in one service.

## Functions involved (`services/<name>/main.py`, line numbers at `6d64fac`)

| Function | D3 | D4 |
|---|---|---|
| delivery `ingest_message` (137) | **edit** | - |
| marketing `ingest_message` (239), purchase and shipment branches | **edit** | - |
| delivery `delete_user` (404) | - | **edit** |
| marketing `delete_user` (516), purchases and delivery_events blocks | - | **edit** |
| shop `create_order` (292) | sets shipment and purchase ID = order ID | - |
| shop `delete_user` (165) | - | same loop; see below |

- D3 and D4 change **different functions in the same two files**. Both act on the same record and owner
  rows, so run the full check again once both are merged.
- Branch `aastha-fixes` (`e721b26`) already edits shop `create_order` and `delete_user`. Any shop change
  for D4 should start from that branch.
- Shop does not leave data silently: when the two deletions overlap, one returns 500 and the retry
  removes the order (checked at `6d64fac`).

## Reading the results

- The check was run against correct behaviour (distinct IDs; deletions one after the other) and passed.
  It has not been run against a real fix.
- `timed out waiting for both deletes paused` is not a failure: it means one deletion now waits for the
  other. The PASS/FAIL line decides.
- A D3 fix that discards the colliding message will still fail `user 2 keeps own copy`.
