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
| Finite **in-flight** timeout with **cancel + wait-until-worker-exit** (never return while alive; no `WORKER_NOT_TERMINATED` flock-release path). Overall deadline is the **enforced** cut (`ENFORCED_TIMEOUT_KIND=OVERALL_DEADLINE`); phase connect/response/body are **declared only** (`PHASE_TIMEOUTS_ENFORCED=False`). Cancel-unresponsive → keep waiting; process kill is **C3 isolation**. Local mock delayed headers/body/trickle + cancel-exception tests. | Ops wiring, host timers, real MD06 schedule on MiniPC |
| **Live HTTPS blocked** without C3 ops authorization. Explicit `md08c2_synthetic_transport` contract. Constants alone never authorize live HTTPS. | Separate MiniPC ops activation (C3 code lands separately) |
| Pilot DB identity bind + **pre-HTTP** identity/active; progress **`hold_lock` held continuously** from pre-persist revalidation through DB commit and progress advance (no mid unlock; nested `hold_lock` → `MD08_PROGRESS_LOCK_REENTRY`) | Arbitrary instruments / 3Y/5Y |
| Parse/validate; US older BYMD filtered; **after window-end / abnormal dates fail-closed**; no auto pagination/retry | US max rows / depth / continuation (UNCONFIRMED) |
| PriceBar RAW/PARTIAL/`is_final=false`/`source_observed_at=null`; conflict → rollback + `ConflictFailureRef`; `DbCommitProof` only after commit path | — |
| Explicit empty-window commit contract (**no silent no-op default**). FakeStore is **synthetic**, not PostgreSQL proof. | — |
| **Isolated folio_ci PostgreSQL** (`scripts/test_md08c2_persist_isolated_ci.py`): insert/unchanged; mid-batch conflict rolls back **new** rows; concurrent same-key 1+1 unchanged; collector+session_factory progress-fault replay; thread join/cleanup. Prior Hosted CI green on `8f3b86c`/`d97215e`; re-verify after this boundary push. | FakeStore ≠ PG PASS; ops/live MiniPC DB still forbidden |
| Empty/short/ambiguous → `UNVERIFIED_*`; processing-complete ≠ coverage/history-end | Official holiday calendar attestation |
| Preserves C1 shared lock, cap40, MD06 reservation/priority, durable intent, slice; default OFF → 0 outbound | Collector CLI (**C3**) |

---

## C2 / C3 live-activation gates

| Gate | Owner | Status |
|------|-------|--------|
| Finite **in-flight** transport timeout + cancel/terminate | **MD08C2** (`FiniteInFlightTransport`) | **Implemented** (synthetic + local mock HTTP) |
| Process **hard timeout** around collector invocation | **MD08C3** CLI/process isolation | **Implemented in MD08C3** (see `docs/MD08C3_COLLECTOR_RUNTIME.md`) |
| Live HTTPS / MiniPC enablement | C3 + separate ops approval | **Default blocked** (`ops_live_https_authorized()` needs verified env) |
| C1 `_TimeoutTransport` pre-call deadline | C1 | **Not** mid-request enforcement |

`C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED=True`,
`C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED=True` (after MD08C3),
`LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE=False`,
`ops_live_https_authorized() → False` unless verified owner envs are set.
Do **not** enable MiniPC live long-history collection without separate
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
2. **Enforced** timeout = overall monotonic deadline (`ENFORCED_TIMEOUT_KIND`).
   Phase connect/response/body are declared budgets only
   (`PHASE_TIMEOUTS_ENFORCED=False`) — not separate mid-request cuts in C2.
3. On overall overrun: call `cancel_in_flight` (exceptions swallowed), then
   **wait until the worker exits** before raising `MD08_C2_TRANSPORT_TIMEOUT`.
4. Cancel-unresponsive workers: keep waiting / retry cancel. **Do not** raise a
   path that returns while the worker lives (that would release shared flocks).
   Permanent stuck process kill = **C3 process hard timeout / isolation**.
5. Live `KisHttpsTransport` → `MD08_C2_LIVE_HTTPS_BLOCKED_UNTIL_C3`.

---

## Persistence / progress contracts

1. HTTP via C1 `authorized_http_get` only (MD06 → progress hold → KIS flock).
2. Normalize + filter; US older-than-start dropped; after-end rejected.
3. `classify_provider_reply_coverage` — empty/short/KR-100 never prove history end.
4. Progress `hold_lock` spans **pre-persist revalidation → DB commit / conflict →
   progress advance** without mid unlock. Nested `hold_lock()` →
   `MD08_PROGRESS_LOCK_REENTRY`; nested `_with_lock` OK.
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
- **MD08C3**: landed as Draft (process hard timeout + HTTPS adapter + CLI;
  still default OFF; see `docs/MD08C3_COLLECTOR_RUNTIME.md`).
