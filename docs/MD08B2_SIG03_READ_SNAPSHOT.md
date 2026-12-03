# MD08B2 — SIG03 read-snapshot consistency (`COUNT(*) OVER()`)

## Scope
Required MD08A §7 prerequisite before long-history enablement. Unify SIG03
stored-bar loading so matching-row **total** and the **latest ≤120** analysis
rows come from **one SQL statement**.

Out of scope: MD08 live collection, schema migration, KIS/token, ops deploy,
trade signals/alerts, AGENTS/ROADMAP edits (owned elsewhere), raising
`MAX_INPUT_BARS`, changing rolling 90d evaluation semantics.

## Problem
`_load_backtest_snapshot` previously ran:

1. `COUNT(*)` with RAW/PARTIAL/nonfinal filters
2. `SELECT … ORDER BY session_date DESC LIMIT 120`

Same SQLAlchemy session, but **not** one statement snapshot. Concurrent MD06
(or future MD08) inserts can make `stored_before_truncation` disagree with the
selected rows (including `stored_before_truncation < replay_input_rows`).

## Fix
In `backend/app/md07_reference_history.py`:

- `_snapshot_stmt(filters)` builds one statement:
  - same RAW / PARTIAL / `is_final=false` / `source_observed_at IS NULL` /
    `session_date ≤ latest_allowed` filters
  - `COUNT(*) OVER()` as `snapshot_total`
  - `ORDER BY session_date DESC LIMIT 120`
- Empty result → `total=0`, `truncated=false`, empty bar tuple
- Non-empty → `stored_before_truncation = snapshot_total`, analysis input =
  chronological reverse of the limited rows, `input_truncated = total > 120`
- Fail closed if `len(selected) != min(total, 120)`

SIG03D API/DTO/Decimal/flags, rolling 90d evaluation window, and max-120 bound
are unchanged. GET remains read-only (no KIS, no DB writes).

## Tests

| Layer | Location | Covers |
|-------|----------|--------|
| SQLite API | `backend/tests/test_md08b2_sig03_read_snapshot.py` | empty / 59 / 60 / 62 / 120 / 121 / 200, filter isolation (other instrument / ADJUSTED / future session), loader direct checks, SIG01–03 regressions |
| Existing SIG03D | `backend/tests/test_sig03d_reference_backtest_api.py` | prior contracts retained |
| Frontend DTO | `frontend/src/referenceBacktest.test.mjs` + `testdata/sig03d/*` | `stored_before_truncation` vs truncation rules unchanged |
| **PostgreSQL concurrent** | `backend/scripts/test_md08b2_snapshot_isolated_ci.py` | empty/filter/121/200; concurrent latest+older inserts; split COUNT/SELECT race contrast; during-insert OVER() consistency |

**Do not claim PostgreSQL concurrency PASS from SQLite alone.**

Isolated PG script guard: `FOLIOSENTRY_MD08B2_ISOLATED_DB_TEST=yes` and
loopback `folio_ci` / `folio_ci` only. Wired into `auth-db-migration` after
MD04C4. No ops DB access.

## Verification markers (isolated PG)
- `FOLIOSENTRY_MD08B2_EMPTY_SNAPSHOT_PASS`
- `FOLIOSENTRY_MD08B2_FILTER_ISOLATION_PASS`
- `FOLIOSENTRY_MD08B2_TRUNCATION_121_PASS`
- `FOLIOSENTRY_MD08B2_LARGE_200_PASS`
- `FOLIOSENTRY_MD08B2_CONCURRENT_INSERT_SNAPSHOT_PASS`
- `FOLIOSENTRY_MD08B2_SPLIT_COUNT_SELECT_RACE_DEMONSTRATED`
- `FOLIOSENTRY_MD08B2_OVER_SNAPSHOT_CONSISTENT_AFTER_INSERT_PASS`
- `FOLIOSENTRY_MD08B2_DURING_INSERT_SNAPSHOT_PASS`
- `FOLIOSENTRY_MD08B2_PG_CONCURRENCY_PASS`

## Forbidden
Ops/MiniPC changes, live KIS, tokens, ops DB write/migration, new dependencies,
live collection, main merge, deploy, trade signals/alerts.
