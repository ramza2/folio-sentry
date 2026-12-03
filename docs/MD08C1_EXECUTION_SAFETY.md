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

**Verified execution-safety control ≠ verified ops wiring.**

---

## Safety follow-up (review)

1. **TOCTOU closed:** `inspect_http_preflight` is **advisory only**. Authoritative
   MD08 cap40 / reservation / schedule / token / approval / attempt checks run
   inside the KisSharedState flock via `HttpCriticalGate.before_token_http` and
   `before_quote_http` immediately before each outbound HTTP. MD05/MD06 omit the
   gate — contracts unchanged. Lock order `md06 → md08(hold) → kis` (no invert /
   deadlock).
2. Concurrent MD05 spend after advisory preflight cannot authorize MD08; under
   flock MD05 hits `KIS_SHARED_LOCK_BUSY`.
3. **INTENT_RECORDED** means request outcome may be unclear — `pause_wait` /
   `clear_http_intent` cannot delete it. `abort_intent_before_http` only when the
   same attempt is proven to have had **no** debit/HTTP yet. Crash ⇒ replay.
4. `resume_http_window_replay` / `recover_interrupted_running` burn **only**
   instruments with active intent (incl. `key=None`); no legacy burn-all bypass;
   peer active intents are not silently wiped. Max 3 real replays.
5. **Bounded slice:** default max 1 window per execution lock; cumulative window
   count + wall-clock deadline; finite transport timeout; MD06 headroom before
   next window/timer; schedule provider re-query; stale/missing fail-closed.
6. Path/TR/params built from approved market/symbol/current window/RAW +
   `exchange_mic` (`bind_raw_daily_request`). Arbitrary caller params forbidden.
   Invalid US/KR exchange identity ⇒ `MD08_EXEC_C2_EXCHANGE_IDENTITY_REQUIRED`.
7. Execution lock ownership is thread-bound; MD06 dir must match
   `KisSharedState.directory`.
8. State schema `MD08C1_PROGRESS_V1`; prior `MD08B1_PROGRESS_V2` rejected
   (`MD08_PROGRESS_SCHEMA_UPGRADE_REQUIRED`). Approval/cancel/attempt validated
   under held progress lock during the critical gate.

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
reference inserts, coverage→COMPLETE, trade signals/alerts, new dependencies.

## Next
- **MD08C2/C3**: gated collector wiring behind this controller (still default OFF)
  + synthetic then separately approved live pilot.
