# MD08C1 — Long-history execution safety (default OFF)

Status: **execution-safety controller only**. No collector CLI/API wiring
(MD08C2/C3), no live KIS, tokens, MiniPC ops, DB connect/write/migration,
deploy, main merge, trade signals, or alerts.

Base: `main@388480fac3dea28d3a2af92766f4f809b1479a59` (includes MD08B1 PR **#55**
merge; reported hosted CI success on that lineage is separate from this Draft).

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`,
`docs/MD08B1_LONG_HISTORY_PLANNER.md`, `docs/MD08B2_SIG03_READ_SNAPSHOT.md`,
`docs/MD06D_TOKEN_READINESS.md`, MD05 shared-state contracts.

---

## What this PR verifies vs what remains unverified

| Verified in MD08C1 (synthetic) | Unverified / deferred |
|--------------------------------|------------------------|
| Execution-safety **control** paths: MD06 flock mutual exclusion, lock order, timeout/release, dual-market TZ/DST revalidation, budget headroom, under-flock pre-HTTP gates, durable HTTP intent, wait vs HTTP replay (max 3), peer isolation, approval/cancel, default OFF → 0 outbound | Ops wiring, host timers, real MD06 schedule observation on MiniPC |
| Shared `md06-collector.lock` **without** creating MD06 attempt markers | Actual collector CLI / owner POST (C2/C3) |
| `KisSharedState.inspect_http_preflight` + `call_quote` with **synthetic** transport | Live KIS / new token / production shared-state mount |
| Atomic `md08-state.json` HTTP intent fields + B1/B2 regressions | DB inserts, reference storage, coverage promotion |

**Verified execution-safety control ≠ verified ops wiring.** Merge/CI of this
Draft does not authorize MiniPC enablement or live collection.

---

## Modules

| File | Role |
|------|------|
| `backend/app/md08_execution_safety.py` | Default-OFF controller; MD06 lock; schedule/budget revalidation; durable intent + authorized HTTP gate |
| `backend/app/md08_progress_store.py` | Extended with per-instrument `http_intent_*` fields; peer-aware HTTP replay |
| `backend/app/kis_shared_state.py` | `inspect_http_preflight` under flock (no debit) |
| `backend/tests/test_md08_execution_safety.py` | Synthetic clock/ledger/schedule/transport + temp lock/state |

Flags (both default off / forbidden):
- `FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED=yes`
- `FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED=yes` (independent; default deny)

---

## Safety contracts

1. **Default OFF** — disabled controller raises before any transport call.
2. **Share MD06 collector lock + KisSharedState** — real flock mutual exclusion;
   lock order: schedule → `md06-collector.lock` → MD08 progress flock → KIS flock;
   bounded slice; lock timeout; safe release. **Never** creates/deletes MD06
   per-date attempt markers.
3. **Revalidate KR/US now** (TZ/DST), window, service/timer flags, next timers;
   schedule `UNCLEAR` → fail closed; leave MD06 headroom before scheduled runs
   (`effective_cap=min(shared,40)`, spendable after reserved).
4. **Immediate pre-HTTP under shared flock** — rolling 24h ledger, effective cap
   40, MD06 reserved, 1.25s spacing, token readiness, 24h issue gap,
   approval/cancel. Manual shared cap 60 preserved; MD08 new token default
   forbidden.
5. **Durable HTTP intent** in `md08-state.json` (`NONE` /
   `INTENT_RECORDED` / `REQUEST_ATTEMPTED`) before request; unclear crash after
   intent remains replay-eligible via explicit recovery.
6. **After real HTTP** — `resume()` bypass forbidden; max **3** real replays per
   window; budget/token/MD06 waits **without** request must not burn replay;
   no peer-instrument replay charges (`resume_http_window_replay(key)`).
7. **Approval** — id, instrument identity, fixed 365d pilot span, attempt
   identity, cancel; approval-scope mutation forbidden.
8. **Stale RUNNING recovery** only after acquiring real execution lock via
   `recover_stale_running`; duplicate run / concurrent resume blocked.
9. Preserve MD05/MD06D/SIG03/MD08B safety policies (PARTIAL/nonfinal,
   reference_only, no trade/alert).

---

## Out of scope (C2/C3+)
Collector CLI/API, Compose overlays, MiniPC deploy, live KIS, DB migration /
reference inserts, coverage→COMPLETE, trade signals/alerts, new dependencies.

## Next
- **MD08C2/C3**: gated collector wiring behind the same controller (still
  default OFF) + synthetic then separately approved live pilot.
