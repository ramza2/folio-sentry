# MD08B1 — Long-history planner + progress store (offline)

Status: **offline scaffolding only**. No live KIS, tokens, MiniPC ops, DB
writes/migrations, collector wiring, deploy, main merge, trade signals, or
alerts.

Baseline for MD08B1 work originally: `main@35af8a3` (MD08A PR #53).
Draft PR #55 is restacked onto `main@f9bb1ed` after **MD08B2 PR #54** merge
(`COUNT(*) OVER()` SIG03 read snapshot). This branch must not alter MD08B2
semantics.

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`,
`docs/MD08B2_SIG03_READ_SNAPSHOT.md`.

---

## Scope split (MD08B)

| Slice | Contents | This PR |
|-------|----------|---------|
| **MD08B1** | Pure planner + durable progress store + synthetic tests | **Yes** |
| **MD08B2** | SIG03 `COUNT(*) OVER()` read-snapshot consistency + empty/PG concurrent-insert tests | **On main via #54** (included by rebase; do not modify here) |

MD08C gated collector is separate and must implement the exported
`MD08C_CONTRACT` (mutual exclusion, bounded slice, pre-HTTP revalidation;
**lock-check alone ≠ safety**; **planner allow ≠ execution approval**).

---

## Modules

| File | Role |
|------|------|
| `backend/app/md08_long_history_planner.py` | Window math, pilot approval, dynamic budget reservation, MD06 allow-to-run, coverage classification, MD08C contract constants |
| `backend/app/md08_progress_store.py` | **Single** atomic `md08-state.json` (job + instruments); strict JSON validation; start/resume/recover; post-commit advance |
| `backend/tests/test_md08_long_history_planner.py` | Synthetic + fault-injection offline tests only |

No new runtime dependencies. No FastAPI routes. No SQLAlchemy sessions. No
network.

---

## Planner contracts

### Calendar windows
- Inclusive span **≤100 calendar days** — mirrors `kis_readonly.fetch_daily`
  `(end - start).days ≤ 99`.
- Contiguous oldest-first windows: **no gaps, no overlaps, exact target
  boundaries**, reject duplicates.
- **KR wording:** ≤100 calendar days does **not** mean “>100 valid trading bars
  in one window.” Official KR example ≤100 **rows/call** is separate. Exactly
  100 KR rows with a multi-day window → `UNVERIFIED_COVERAGE_KR_ROW_CAP_AMBIGUOUS`.
- US max rows / depth / continuation remain **UNCONFIRMED** (`us_max_rows_per_call=None`).

### Pilot approval (fixed)
- Scope `PILOT_1Y_005930_AAPL` only: instruments **005930** + **AAPL**, depth
  **1Y** only.
- `create_job` **revalidates** each plan against `plan_instrument(...)` for the
  approved 1Y span; arbitrary/tampered plans cannot bypass instruments or span.
- Merge of this PR is **not** live-collect approval.

### Dynamic budget reservation
- Shared ledger caps remain **40 auto / 60 manual**.
- `effective_cap = min(shared_cap, 40)`;
  `spendable = max(effective_cap − used − reserved, 0)`.
- Shared cap **60 must never** let MD08 rolling total exceed **40**.
  `used ≥ 40` → pause `MD08_USED_AT_OR_ABOVE_SPEND_CAP`.
- Both markets’ MD06 schedule must be `schedule_clarity=KNOWN`; **UNCLEAR →
  fail closed** (`MD08_MD06_SCHEDULE_UNCLEAR`).
- Token unusable **and** new issue unapproved → pause
  `MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED` (default deny new token).

### Allow-to-run (planner only)
Market-local Tue–Sat 06:00–12:00 plus timer/lock/service flags. **Either
market’s** MD06 active window / lock / collect service (or unclear schedule)
⇒ `allowed=False`. Bounded slice required. **`allowed=True` is not MD08C
execution approval**; real mutual exclusion remains a separate MD08C
requirement.

### Coverage vs processing
Empty/short/ambiguous replies → `UNVERIFIED_*`. Processing-complete ≠ coverage
proof ≠ history end.

---

## Progress store contracts (safety follow-up)

- **One** durable file: `md08-state.json` (originally schema `MD08B1_PROGRESS_V2`;
  MD08C1 bumps to `MD08C1_PROGRESS_V1` with required `http_intent_*` fields —
  prior V2 blobs fail closed) holding job + all instruments — eliminates
  multi-file crash inconsistency.
- Private directory **0700**, state/lock **0600**, exclusive flock.
- Atomic write: temp → `fsync` → `rename` → parent-dir `fsync`.
- **Strict JSON validation:** no type coercion; exact bool/int/str; enums; UUID;
  ISO dates; approval/policy; window/index/identity; safety flags; cross-state
  invariants; fail closed on corruption.
- **Load revalidation:** every state load re-checks exact pilot
  `KR:005930`/`US:AAPL`, approval id, fixed 365d span, and canonical window
  plan — same contract as `create_job`.
- **Resume paths:** `start()` (PENDING→RUNNING); `resume()` after
  wait/budget/token pause (**does not** burn HTTP replay limit);
  `resume_http_window_replay()` / `recover_interrupted_running()` for real
  HTTP attempt replay (**burns** toward `MAX_HTTP_WINDOW_REPLAYS=3`).
  `transition_job("RUNNING")` is **forbidden**.
- Terminal job (FAILED / CANCELLED / COVERAGE_STOP) **must not** leave peer
  instruments RUNNING; peers are cancelled consistently while already
  `PROCESSING_COMPLETE` instruments are preserved.
- **`DbCommitProof`** binds `job_id` + instrument + current window + `attempt_id`
  as a **caller assertion**, not a verified database commit. Advance only
  while **both** job and instrument are `RUNNING`.
- **`ConflictFailureRef`** is a **separate failure contract** for conflict
  rollback (not a DB commit assertion). `advance_after_db_commit(..., conflict=)`
  is rejected (`MD08_PROGRESS_USE_CONFLICT_FAILURE`).
- Counts: reject negative/non-int; per-window `inserted+unchanged` ≤ inclusive
  calendar days; cumulative/index/state invariants validated on load/save.
- `PROCESSING_COMPLETE` still has `coverage_verified=false` /
  `history_end_proven=false`.

---

## Explicit MD08C handoff (`MD08C_CONTRACT`)

MD08C must still provide:
1. Real MD06 mutual exclusion for **both** markets (active window / lock /
   collect service priority — not planner simulation alone),
2. Bounded slice execution under MD08 spend cap ≤40,
3. Immediate pre-HTTP revalidation under KIS flock,
4. Progress advance only after real DB commit + matching proof assertion,
5. Empty/short → never COMPLETE/history-end.

**Planner allow-to-run ≠ execution approval.** Lock-check alone ≠ safety.

---

## Out of scope / forbidden in this PR
Live KIS, token issue, ops access, DB migration/writes/connect, changing
MD08B2 snapshot semantics, collector CLI/API, feature flags enablement, deploy,
main merge, trade signals/alerts, new dependencies.

## Next
1. **MD08C1** (done on follow-up branch): default-off **execution safety
   controller** implementing real mutual exclusion / pre-HTTP / durable intent
   pieces of `MD08C_CONTRACT` — see `docs/MD08C1_EXECUTION_SAFETY.md`.
   Verified control ≠ ops wiring.
2. **MD08C2/C3** — gated collector CLI/API wiring on top of C1 (still default
   OFF).
3. Separate owner approvals for MiniPC deploy and 1Y pilot collect.

## Merge note
PR #55 merged to `main@388480f` with reported hosted CI success. MD08C1 is an
independent Draft and must not treat that merge as live-collect or ops
enablement.
