# MD08C1 — Long-history execution safety (default OFF)

Status: **execution-safety controller only**. No collector CLI/API wiring
(MD08C2/C3), no live KIS, tokens, MiniPC ops, DB connect/write/migration,
deploy, main merge, trade signals, or alerts.

Base: `main@388480fac3dea28d3a2af92766f4f809b1479a59` (MD08B1 PR **#55** merge;
reported hosted CI success on that lineage is separate from this Draft).

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`,
`docs/MD08B1_LONG_HISTORY_PLANNER.md`, `docs/MD08B2_SIG03_READ_SNAPSHOT.md`,
`docs/MD06D_TOKEN_READINESS.md`, MD05 shared-state contracts.

---

## What this PR verifies vs what remains unverified

| Verified in MD08C1 (synthetic) | Unverified / deferred |
|--------------------------------|------------------------|
| Execution-safety **control**: MD06 flock mutual exclusion, lock order, timeout/release, dual-market TZ/DST revalidation, budget headroom, **in-flock** pre-HTTP gates (token POST + quote GET), durable HTTP intent, wait vs HTTP replay (max 3), peer isolation, approval/cancel, default OFF → 0 outbound | Ops wiring, host timers, real MD06 schedule observation on MiniPC |
| Shared `md06-collector.lock` **without** creating MD06 attempt markers | Actual collector CLI / owner POST (C2/C3) |
| `HttpCriticalGate` inside `call_quote` + MD05 concurrency under flock | Live KIS / new token / production shared-state mount |
| Atomic `md08-state.json` schema `MD08C1_PROGRESS_V1` + B1/B2 regressions | DB inserts, reference storage, coverage promotion |
| Active-intent re-entry block; invocation-only pre-debit abort; slice charge at attempt start; hold_lock thread ownership; no-intent RUNNING recovery without replay burn | **C2 finite in-flight transport timeout** and **C3 process hard timeout** (required before any live activation) |

**Verified execution-safety control ≠ verified ops wiring.**
**`_TimeoutTransport` is a pre-call monotonic deadline check only — it does not interrupt an in-flight HTTP body.**

---

## Safety boundaries (final)

1. **TOCTOU closed:** `inspect_http_preflight` is **advisory only**. Authoritative
   MD08 cap40 / reservation / schedule / token / approval / attempt checks run
   inside the KisSharedState flock via `HttpCriticalGate.before_token_http` and
   `before_quote_http` immediately before each outbound HTTP. MD05/MD06 omit the
   gate — contracts unchanged. Lock order `md06 → md08(hold) → kis` (no invert /
   deadlock).
2. Concurrent MD05 spend after advisory preflight cannot authorize MD08; under
   flock MD05 hits `KIS_SHARED_LOCK_BUSY`.
3. **INTENT_RECORDED** means request outcome may be unclear — `pause_wait` /
   `clear_http_intent` cannot delete it. `abort_intent_before_http` only for
   intents this process recorded under the current `hold_lock` **and** still
   pre-debit (process-local abort allowance). Crash leftovers ⇒ abort forbidden ⇒
   recovery/replay required.
4. **`authorized_http_get` entry** under held progress flock rejects any active
   durable intent (`MD08_EXEC_ACTIVE_INTENT_REQUIRES_RECOVERY`). External re-call
   must recover/replay to mint a new attempt id. Within one `call_quote`,
   token POST → quote GET may reuse the same invocation intent.
5. `resume_http_window_replay` / `recover_interrupted_running` burn **only**
   instruments with active intent; **stale RUNNING + intent NONE** recovers with
   attempt-id rotation and **no** replay charge. Peer active intents are not
   silently wiped. Max 3 real replays. `resume_http_window_replay` still requires
   intent (no legacy burn-all).
6. **Bounded slice:** default max 1 window per execution lock; usage is charged at
   **HTTP attempt start** (not only on success) so failed retries cannot bypass
   the limit; wall-clock + **monotonic** deadline re-checked in the critical gate;
   finite timeout value validation; MD06 headroom; schedule provider re-query;
   stale/missing fail-closed.
7. Path/TR/params built from approved market/symbol/current window/RAW +
   `exchange_mic` (`bind_raw_daily_request`). Arbitrary caller params forbidden.
   Invalid US/KR exchange identity ⇒ `MD08_EXEC_C2_EXCHANGE_IDENTITY_REQUIRED`.
8. Execution lock ownership is thread-bound; progress `hold_lock` / nested
   `_with_lock` require the same owning thread. MD06 dir must match
   `KisSharedState.directory`.
9. State schema `MD08C1_PROGRESS_V1`; prior `MD08B1_PROGRESS_V2` rejected
   (`MD08_PROGRESS_SCHEMA_UPGRADE_REQUIRED`). Approval/cancel/attempt validated
   under held progress lock during the critical gate.

---

## C2 / C3 required gates before live activation

| Gate | Owner | Status in C1 |
|------|-------|--------------|
| Finite **in-flight** overall-deadline timeout + cancel + wait-until-worker-exit (never return while alive; C3 process isolation for stuck workers) | MD08C2 adapter | **Implemented in MD08C2** (synthetic + local mock HTTP; see `docs/MD08C2_COLLECTOR_PERSISTENCE.md`) |
| Process **hard timeout** around collector invocation | MD08C3 CLI/process isolation | **Implemented in MD08C3** (see `docs/MD08C3_COLLECTOR_RUNTIME.md`) |
| Live HTTPS / MiniPC enablement | C3 + separate ops approval | **Default blocked** until verified owner envs |
| C1 `_TimeoutTransport` pre-call deadline check | C1 | Synthetic only; **not** mid-request enforcement |

`LIVE_ACTIVATION_REQUIRES_C2_C3_TIMEOUTS=True` documents the policy.
C2 alone must **not** authorize live; timeout constants alone never PASS live
HTTPS. MiniPC live long-history collection still requires separate owner
approval after C3.

---

## Modules

| File | Role |
|------|------|
| `backend/app/md08_execution_safety.py` | Default-OFF controller |
| `backend/app/md08_progress_store.py` | `MD08C1_PROGRESS_V1` + intent phases + peer-aware replay |
| `backend/app/kis_shared_state.py` | Advisory preflight + optional `HttpCriticalGate` |
| `backend/tests/test_md08_execution_safety.py` | Synthetic concurrency/fault tests |

Flags (default off / forbidden):
- `FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED=yes`
- `FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED=yes`

---

## Out of scope (C2/C3+)
Collector CLI/API, Compose overlays, MiniPC deploy, live KIS, DB migration /
reference inserts, coverage→COMPLETE, trade signals/alerts, new dependencies,
real in-flight transport timeout, process hard timeout.

## Next
- **MD08C2**: landed / merged (collector adapter + persistence + in-flight timeout;
  still default OFF; see `docs/MD08C2_COLLECTOR_PERSISTENCE.md`).
- **MD08C3**: Draft (CLI + process hard timeout + HTTPS adapter; default OFF;
  see `docs/MD08C3_COLLECTOR_RUNTIME.md`).
