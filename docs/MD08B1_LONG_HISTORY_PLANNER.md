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
- **MD08 spend cap ≤40** (`MD08_SPEND_CAP`) even when observing the manual 60
  ledger ceiling.
- Both markets’ MD06 schedule must be `schedule_clarity=KNOWN`; **UNCLEAR →
  fail closed** (`MD08_MD06_SCHEDULE_UNCLEAR`).
- Token unusable **and** new issue unapproved → pause
  `MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED` (default deny new token).
- `spendable = min(max(cap − used − reserved, 0), 40)`.

### Allow-to-run (planner only)
Market-local Tue–Sat 06:00–12:00 plus timer/lock/service flags. **Both markets’
MD06 active window / lock / collect service have priority** over MD08. Bounded
slice required. **`allowed=True` is not MD08C execution approval.**

### Coverage vs processing
Empty/short/ambiguous replies → `UNVERIFIED_*`. Processing-complete ≠ coverage
proof ≠ history end.

---

## Progress store contracts (safety follow-up)

- **One** durable file: `md08-state.json` (schema `MD08B1_PROGRESS_V2`) holding
  job + all instruments — eliminates multi-file crash inconsistency.
- Private directory **0700**, state/lock **0600**, exclusive flock.
- Atomic write: temp → `fsync` → `rename` → parent-dir `fsync`.
- **Strict JSON validation:** no type coercion; exact bool/int/str; enums; UUID;
  ISO dates; approval/policy; window/index/identity; safety flags; cross-state
  invariants; fail closed on corruption.
- **Single resume path:** `start()` (PENDING→RUNNING), `resume()` (PAUSED→RUNNING),
  `recover_interrupted_running()` (explicit crash recovery while RUNNING).
  `transition_job("RUNNING")` is **forbidden** (`MD08_PROGRESS_RESUME_BYPASS_FORBIDDEN`).
- Mutations check parent job + instrument state; terminal
  FAILED/CANCELLED/COMPLETE/COVERAGE_STOP blocks further changes.
- **`DbCommitProof`** binds `job_id` + instrument + current window + `attempt_id`.
  Documented as a **caller assertion**, not a verified database commit
  (`is_verified_database_commit=false`). Advance only while **both** job and
  instrument are `RUNNING`.
- Counts: reject negative/non-int; conflict cannot mix with inserted/unchanged;
  conflict uses separate failure path (`mark_conflict_failure`).
- Crash without advance → same-window idempotent replay under
  `MAX_SAME_WINDOW_RESUME=3`.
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
1. MD08C — default-off gated collector implementing `MD08C_CONTRACT`.
2. Separate owner approvals for MiniPC deploy and 1Y pilot collect.
