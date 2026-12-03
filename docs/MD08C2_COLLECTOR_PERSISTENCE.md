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

| Verified in MD08C2 | Unverified / deferred |
|--------------------|------------------------|
| Finite **in-flight** timeout with **cancel + worker termination before return** (local mock delayed headers/body/trickle; synthetic cancellable transports). C1 pre-call `_TimeoutTransport` alone is **not** a PASS. Shared flock must not release while outbound worker lives. | Ops wiring, host timers, real MD06 schedule on MiniPC |
| **Live `KisHttpsTransport` blocked until C3** + ops authorization. Explicit `md08c2_synthetic_transport` contract. `live_activation_timeouts_ready` / constants alone never authorize live HTTPS. | C3 process hard timeout + real ops activation |
| Pilot DB identity bind + **pre-HTTP** and **pre-persist** identity/active re-check; hold_lock revalidation of RUNNING / approval / attempt / window / `REQUEST_ATTEMPTED` / cancel before commit→progress | Arbitrary instruments / 3Y/5Y |
| Parse/validate; US older BYMD filtered; **after window-end / abnormal dates fail-closed**; no auto pagination/retry | US max rows / depth / continuation (UNCONFIRMED) |
| PriceBar RAW/PARTIAL/`is_final=false`/`source_observed_at=null`; conflict → rollback + `ConflictFailureRef`; `DbCommitProof` only after commit path | — |
| Explicit empty-window commit contract (**no silent no-op default**). FakeStore is **synthetic**, not PostgreSQL proof. | — |
| **Isolated folio_ci PostgreSQL** (`scripts/test_md08c2_persist_isolated_ci.py`): insert, unchanged NOOP, mid-batch conflict full rollback, concurrent INSERT, idempotent replay — Hosted CI **PASS** on `8f3b86c` (`auth-db-migration` + CI gate). Fixtures: KR pads `880010`/`880011`, MD03 OHLC `100/110/90/105`, conflict via OHLC-valid `close+1`. | FakeStore unit tests ≠ PG PASS; ops/live MiniPC DB still forbidden |
| Empty/short/ambiguous → `UNVERIFIED_*`; processing-complete ≠ coverage/history-end | Official holiday calendar attestation |
| Preserves C1 shared lock, cap40, MD06 reservation/priority, durable intent, slice; default OFF → 0 outbound | Collector CLI (**C3**) |

---

## C2 / C3 live-activation gates

| Gate | Owner | Status |
|------|-------|--------|
| Finite **in-flight** transport timeout + cancel/terminate | **MD08C2** (`FiniteInFlightTransport`) | **Implemented** (synthetic + local mock HTTP) |
| Process **hard timeout** around collector invocation | MD08C3 CLI/systemd | **Required, not implemented** |
| Live `KisHttpsTransport` / MiniPC enablement | C3 + separate ops approval | **Blocked** (`ops_live_https_authorized() → False`) |
| C1 `_TimeoutTransport` pre-call deadline | C1 | **Not** mid-request enforcement |

`C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED=True`,
`C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED=False`,
`LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE=False`,
`ops_live_https_authorized() → False`.
Do **not** enable MiniPC live long-history collection until C3 + separate
owner approval.

---

## Modules

| File | Role |
|------|------|
| `backend/app/md08_long_history_collector.py` | Default-OFF collector engine on C1 |
| `backend/tests/test_md08_long_history_collector.py` | Synthetic + local mock HTTP tests |
| `backend/scripts/test_md08c2_persist_isolated_ci.py` | Isolated folio_ci PostgreSQL proof |
| `docs/MD08C2_COLLECTOR_PERSISTENCE.md` | This document |

Flags (default off / forbidden):
- `FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED=yes`
- `FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED=yes`

No new runtime dependencies. No FastAPI routes. No Alembic migration. No CLI.

---

## Transport cancel contract

1. Outbound transports used by C2 must be **synthetic** and **cancellable**
   (`md08c2_synthetic_transport`, `cancel_in_flight`).
2. On overall deadline overrun: call `cancel_in_flight`, then **wait until the
   worker thread exits** (grace) before raising `MD08_C2_TRANSPORT_TIMEOUT`.
3. If the worker cannot be terminated → `MD08_C2_TRANSPORT_WORKER_NOT_TERMINATED`
   (must not treat flock as safely releasable while worker still runs).
4. Live `KisHttpsTransport` → `MD08_C2_LIVE_HTTPS_BLOCKED_UNTIL_C3`.

---

## Persistence / progress contracts

1. HTTP via C1 `authorized_http_get` only (MD06 → progress hold → KIS flock).
2. Normalize + filter; US older-than-start dropped; after-end rejected.
3. `classify_provider_reply_coverage` — empty/short/KR-100 never prove history end.
4. Under progress `hold_lock`: re-check job/instrument RUNNING, approval,
   attempt/window, `REQUEST_ATTEMPTED`, cancel before DB write and again at
   commit→progress boundary.
5. Persist via injected `persist_batch` or Session →
   `insert_reference_daily_batch` with identity `SELECT … FOR UPDATE` re-check.
6. On success: `DbCommitProof` → `advance_after_db_commit`.
7. On conflict after confirmed rollback: `ConflictFailureRef` →
   `mark_conflict_failure`.
8. Empty windows require explicit `empty_commit` (Session begin/commit or
   explicit synthetic callback) — **no default `lambda: None`**.

---

## Out of scope (C3+)
Collector CLI/API, Compose overlays, MiniPC deploy, live KIS, DB migration,
coverage→COMPLETE/history-end, trade signals/alerts, new dependencies,
process hard timeout, ops enablement.

## Next
- **MD08C3**: process hard timeout + gated CLI/ops wiring on top of C1/C2;
  synthetic then separately approved live 1Y pilot.
