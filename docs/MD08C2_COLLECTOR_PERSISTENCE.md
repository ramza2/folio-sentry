# MD08C2 — Long-history collector adapter & persistence (default OFF)

Status: **collector adapter + persistence engine only**. No CLI/systemd/Compose
wiring (MD08C3), no live KIS, tokens, MiniPC ops, DB migration, deploy, main
merge, trade signals, or alerts.

Base: `main@485739e31822e078b31dcb3779f06abc7e6cbd44` (MD08C1 PR **#56** merge;
reported hosted CI success on that lineage is separate from this Draft).

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`,
`docs/MD08B1_LONG_HISTORY_PLANNER.md`, `docs/MD08B2_SIG03_READ_SNAPSHOT.md`,
`docs/MD08C1_EXECUTION_SAFETY.md`, MD05/MD06D shared-state and PriceBar
reference storage contracts.

---

## What this PR verifies vs what remains unverified

| Verified in MD08C2 (synthetic) | Unverified / deferred |
|--------------------------------|------------------------|
| Finite **in-flight** transport timeout (connect/response/body + overall deadline via worker join) — C1 pre-call `_TimeoutTransport` alone is **not** a PASS | Ops wiring, host timers, real MD06 schedule on MiniPC |
| Pilot DB identity bind: `005930/XKRX/KRW`, `AAPL/XNAS/USD` → fixed **365d** plan/current window only | Arbitrary instruments / 3Y/5Y |
| Parse/validate KR/US OHLCV/date/dup/identity/RAW; forbid storing US BYMD rows outside window; no auto pagination/retry | US max rows / depth / continuation (still UNCONFIRMED) |
| PriceBar RAW/PARTIAL/`is_final=false`/`source_observed_at=null` via `insert_reference_daily_batch`; conflict → full txn rollback + `ConflictFailureRef` | Live PostgreSQL concurrency (suite marks **N/A**) |
| `DbCommitProof` only after successful commit; crash before/after commit or progress-save failure → same-window idempotent reprocess (replay max 3); inserted/unchanged not treated as exact first-insert counts after recovery | Real MiniPC crash recovery |
| Empty/short/ambiguous → `UNVERIFIED_*`; processing-complete ≠ coverage/history-end | Official holiday calendar attestation |
| Preserves C1 shared lock, cap40, MD06 reservation/priority, durable intent, slice; default OFF → 0 outbound | Collector CLI / process hard timeout (**C3**) |
| C2 timeout alone does **not** authorize live | C3 hard timeout + real ops activation |

---

## C2 / C3 live-activation gates

| Gate | Owner | Status |
|------|-------|--------|
| Finite **in-flight** transport timeout | **MD08C2** (`FiniteInFlightTransport`) | **Implemented** (synthetic) |
| Process **hard timeout** around collector invocation | MD08C3 CLI/systemd | **Required, not implemented** |
| C1 `_TimeoutTransport` pre-call deadline | C1 | Synthetic only; **not** mid-request enforcement |

`C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED=True`,
`C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED=False`,
`live_activation_timeouts_ready() → False`.
Do **not** enable MiniPC live long-history collection until C3 + separate
owner approval.

---

## Modules

| File | Role |
|------|------|
| `backend/app/md08_long_history_collector.py` | Default-OFF collector engine on C1 controller |
| `backend/tests/test_md08_long_history_collector.py` | Synthetic KIS transport + FakeStore persist tests |
| `docs/MD08C2_COLLECTOR_PERSISTENCE.md` | This document |

Flags (default off / forbidden):
- `FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED=yes`
- `FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED=yes`

No new runtime dependencies. No FastAPI routes. No Alembic migration. No CLI.

---

## Persistence / progress contracts

1. HTTP via C1 `authorized_http_get` only (MD06 → progress hold → KIS flock).
2. Normalize + window filter; US out-of-window BYMD rows dropped; KR extras rejected.
3. `classify_provider_reply_coverage` — empty/short/KR-100-ambiguous never prove history end.
4. Persist with injected `persist_batch` or SQLAlchemy `session_factory` →
   `insert_reference_daily_batch(..., allow_write=True)` under caller commit.
5. On success: `DbCommitProof(job, key, window, attempt)` → `advance_after_db_commit`.
6. On `PRICE_BAR_CONFLICT_NEEDS_REVIEW` after confirmed rollback:
   `ConflictFailureRef` → `mark_conflict_failure` (no window advance).
7. Progress-save failure after commit → same window remains current; recover/replay.

---

## Out of scope (C3+)
Collector CLI/API, Compose overlays, MiniPC deploy, live KIS, DB migration,
coverage→COMPLETE/history-end, trade signals/alerts, new dependencies,
process hard timeout, ops enablement.

## Next
- **MD08C3**: process hard timeout + gated CLI/ops wiring on top of C1/C2;
  synthetic then separately approved live 1Y pilot.
