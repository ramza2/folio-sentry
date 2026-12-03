# MD08B1 — Long-history planner + progress store (offline)

Status: **offline scaffolding only**. No live KIS, tokens, MiniPC ops, DB
writes/migrations, collector wiring, deploy, main merge, trade signals, or
alerts.

Baseline: `ramza2/folio-sentry` `main@35af8a389e007555a7a476129f884afec2ff433b`
(MD08A design merged via PR #53).

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`.

---

## Scope split (MD08B)

| Slice | Contents | This PR |
|-------|----------|---------|
| **MD08B1** | Pure planner + durable progress store + synthetic tests | **Yes** |
| **MD08B2** | Required SIG03 `COUNT(*) OVER()` read-snapshot consistency + empty/PG concurrent-insert tests | **No** (follow-up) |

MD08B2 remains a **required prerequisite** before any live MD08 collect enablement
(MD08A §7). MD08C gated collector is separate and must implement the exported
`MD08C_CONTRACT` (mutual exclusion, bounded slice, pre-HTTP revalidation;
**lock-check alone ≠ safety**).

---

## Modules

| File | Role |
|------|------|
| `backend/app/md08_long_history_planner.py` | Window math, pilot approval, dynamic budget reservation, MD06 allow-to-run, coverage classification, MD08C contract constants |
| `backend/app/md08_progress_store.py` | Job/progress schema, transitions, cancel/resume, atomic 0600 writes, concurrency flock, post-commit advance |
| `backend/tests/test_md08_long_history_planner.py` | Synthetic offline tests only |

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
- `allow_auto_depth_expansion=false`. 3Y/5Y or extra symbols →
  `MD08_DEPTH_REQUIRES_SEPARATE_APPROVAL` /
  `MD08_INSTRUMENT_OUTSIDE_APPROVAL`.
- Merge of this PR is **not** live-collect approval.

### Dynamic budget reservation
Inputs: rolling 24h used slots, cap (**40** auto / **60** manual), KR+US MD06
schedule facts (window / timer / lock / actual target count ≤15), token
headroom (new issue ≥2; usable token needs quote capacity).
`spendable = cap − used − reserved_md06 − reserved_token`. Shortfall → pause
code `MD08_BUDGET_RESERVATION_SHORTFALL`. Caps and 24h token gap unchanged.

### Allow-to-run
Market-local Tue–Sat 06:00–12:00 (`Asia/Seoul` / `America/New_York`, DST-aware)
plus caller-supplied timer/lock flags. **Both markets’ MD06 reservation is
computed first** in the budget step; a market’s MD08 run is denied while that
market’s MD06 window/timer/lock is active.

### Coverage vs processing
`classify_provider_reply_coverage` never returns coverage verified.
Empty/short/ambiguous replies → `UNVERIFIED_*` codes. Processing-complete ≠
coverage proof ≠ history end.

---

## Progress store contracts

- Private directory **0700**, files **0600**, exclusive `md08-job.lock`.
- Atomic write: temp → `fsync` → `rename` → parent-dir `fsync`.
- States: `PENDING|RUNNING|PAUSED|FAILED|CANCELLED|PROCESSING_COMPLETE|COVERAGE_UNVERIFIED_STOP`.
- **`advance_after_db_commit`** requires `DbCommitProof(committed=True)` for the
  **current** window; store does not open DB connections.
- Crash without advance → resume **same window**; `MAX_SAME_WINDOW_RESUME=3`.
- `PROCESSING_COMPLETE` still has `coverage_verified=false` and
  `history_end_proven=false`.
- Corrupt JSON / lock busy → fail closed.

---

## Explicit MD08C handoff (`MD08C_CONTRACT`)

MD08C must still provide:
1. Real MD06 mutual exclusion (not planner simulation alone),
2. Bounded slice execution under spendable budget,
3. Immediate pre-HTTP revalidation under KIS flock,
4. Progress advance only after DB commit,
5. Empty/short → never COMPLETE/history-end.

Planner/store outputs are **not** a live-safety proof.

---

## Out of scope / forbidden in this PR
Live KIS, token issue, ops access, DB migration/writes, MD08B2 snapshot SQL,
collector CLI/API, feature flags enablement, deploy, main merge, trade
signals/alerts, new dependencies.

## Next
1. MD08B2 — SIG03 `COUNT(*) OVER()` snapshot consistency tests.
2. MD08C — default-off gated collector implementing `MD08C_CONTRACT`.
3. Separate owner approvals for MiniPC deploy and 1Y pilot collect.
