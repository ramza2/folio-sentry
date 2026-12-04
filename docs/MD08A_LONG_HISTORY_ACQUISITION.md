# MD08A — Long reference history acquisition (design only)

Status: **design / plan only**. No feature code, live KIS, tokens, ops access,
DB migration/writes, manual collection, new dependencies, deploy, main merge,
trade signals, or alerts in this step.

Baseline: `ramza2/folio-sentry` `main@65642252bf36cdd5a160b024e3b4044d46f61c9d`
(ops SIG03 deploy/browser acceptance evidence recorded below and in
`AGENTS.md` / `ROADMAP.md`).

Related contracts (read-only inputs to this design):
`docs/PHASE1_MARKET_DATA_ADAPTER.md`, `docs/MD05A_MANUAL_KIS_DAILY_REFERENCE.md`,
`docs/MD06_REFERENCE_DAILY_COLLECTION.md`, `docs/MD06D_TOKEN_READINESS.md`,
`docs/MD03_PRICE_BAR_STORAGE.md`, `docs/MD04C5_OFFLINE_SOURCE_REVIEW.md`,
`docs/SIG01A_REFERENCE_INDICATORS.md`,
`docs/SIG03A_REFERENCE_DATA_READINESS.md` … `docs/SIG03D_REFERENCE_BACKTEST_UI.md`,
`docs/AUTH_DESIGN.md`.

---

## 0. Goal and non-goals

### Goal
Define a **safe, owner-approved, incremental** path to acquire **longer than
90-calendar-day** KIS RAW daily reference history for selected real instruments,
without weakening MD06D daily collection priority, shared token/rate gates, or
SIG03 research safety (`reference_only`, no trade/alert authorization).

### Non-goals (this design and all MD08* code until separately approved)
- Live KIS calls, new token issue, MiniPC ops, DB schema/migration, deploy
- Raising auto/manual HTTP caps or shortening `MIN_TOKEN_ISSUE_GAP`
- Claiming FINAL/VALID/provider finality, corporate-action correctness, or
  exchange-calendar completeness
- Trade signals, alerts, DEMO mixing, ADJUSTED persistence as the default store
- Silent full-universe backfill; unattended multi-day crawls without durable
  pause/resume and owner scope
- Treating empty/short provider replies as proven history end

---

## 1. Confirmed KIS KR/US daily contracts (in-repo + official KR example)

These are **implemented FolioSentry contracts** and one **official KR example
statement**. They are not a substitute for every upstream portal sentence.

| Item | KR | US |
|------|----|----|
| Path | `/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice` | `/uapi/overseas-price/v1/quotations/dailyprice` |
| TR | `FHKST03010100` | `HHDFS76240000` |
| Period | `FID_PERIOD_DIV_CODE=D` | `GUBN=0` (daily) |
| Window request | `FID_INPUT_DATE_1` / `FID_INPUT_DATE_2` inclusive range | `BYMD` = **end** date only (no start param) |
| RAW selector (this app) | `FID_ORG_ADJ_PRC=1` | `MODP=0` |
| ADJUSTED selector (this app) | `FID_ORG_ADJ_PRC=0` | `MODP=1` |
| Host | real investment `https://openapi.koreainvestment.com:9443` only | same |
| Orders/balances | allowlist reject | allowlist reject |

### Two different “100” limits (do not conflate)

| Limit | What it is | Evidence | Market |
|-------|------------|----------|--------|
| **App calendar window** | FolioSentry rejects `(end − start).days > 99` → request span **≤100 calendar days** | `kis_readonly.fetch_daily` | KR + US (app gate) |
| **Official KR max rows / call** | Official example docstring: real/demo account, **한 번의 호출에 최대 100건**; end-date arg note “최대 100개” | [koreainvestment/open-trading-api `inquire_daily_itemchartprice.py`](https://github.com/koreainvestment/open-trading-api/blob/74b0a082fa67a0be5bf53f561719c853890ed2df/examples_llm/domestic_stock/inquire_daily_itemchartprice/inquire_daily_itemchartprice.py) (same upstream pin as MD04C5) | **KR only** (example text) |
| App defensive batch reject | `output2` length **>200** → reject | `market_data.normalize_kis_daily_response` | KR + US (app gate) |

Implications for KR window planning:
- A ≤100 **calendar-day** request can still contain **more than 100 trading
  sessions** only in theory; the official example caps **returned rows at 100**.
  MD08 planners must therefore treat KR as **≤100 rows per GET**, not merely
  ≤100 calendar days. Prefer windows that cannot exceed 100 sessions (e.g.
  shorter calendar spans or trading-day-aware slicing once a calendar is
  attested — until then stay conservative and fail closed on unexpected truncation).
- Receiving exactly 100 KR rows does **not** prove the calendar window was fully
  covered; it may indicate row-cap truncation → `UNVERIFIED_COVERAGE` (§3 / §5).

**US max rows per response, historical depth, and continuation/pagination remain
`UNCONFIRMED`** (§2). Do not copy the KR “100건” example onto US `dailyprice`.

### App-enforced period / count / page limits
| Gate | Value | Source |
|------|-------|--------|
| Max calendar span per `fetch_daily` | `(end - start).days ≤ 99` → **≤100 calendar days** | `kis_readonly.py` |
| Max accepted `output2` rows | **200** (batch reject above) | `market_data.normalize_kis_daily_response` |
| Pagination / cursor | **None implemented** | no next-page protocol in code |
| MD05A manual window | market-local yesterday −14d … yesterday, RAW, 1 GET | `md05_manual_reference.py` |
| MD06 auto window | **90 calendar days** inclusive ending yesterday; **1 GET / active instrument / run** | `md06_daily_collector.py` `LOOKBACK_DAYS=89` |
| MD06 targets | ≤15 active per market; exceed → fail before HTTP | `MAX_TARGETS=15` |
| Shared quote spacing | **1.25s** min between quote attempts | `kis_shared_state.MIN_QUOTE_GAP` |
| Rolling 24h HTTP budget | auto caller **40**, manual **60** (token POST counts) | MD06 / shared state |
| Token issue gap | **24h** rolling (`MIN_TOKEN_ISSUE_GAP`); new issue needs ≥2 slots | shared state + MD06D |
| Storage basis | RAW only for reference writes; `PARTIAL` / `is_final=false` / `source_observed_at=NULL` | `insert_reference_daily_batch` |
| Dedupe | same identity key → NOOP if identical OHLCV; conflict if different | `on_conflict_do_nothing` + `_same_values` |
| US post-filter | keep only bars with `start ≤ session_date ≤ end` after BYMD response | `kis_readonly.fetch_daily` |

US note (confirmed in code comments): BYMD may return rows **older than** the
requested start; FolioSentry filters to the window and **must not** treat a
short reply as holiday proof or full coverage.

MD07 display remains **30|90 calendar-day** chart ranges over stored
RAW/PARTIAL/nonfinal bars. SIG01/SIG02 use the same 90d snapshot. SIG03D loads
up to **120** latest matching bars for research (`MAX_INPUT_BARS`).

---

## 2. Officially unconfirmed items — no guessing

Do **not** invent values for the following in MD08 implementation until
documented from an approved upstream source **and** (where needed) a separate
owner-approved measurement. Treat as `UNCONFIRMED`:

1. **US max rows per `dailyprice` response**, US historical depth, and any
   US/KR **continuation / pagination** protocol (`NXT_*`, page index, “more”
   flag). FolioSentry implements none. KR official example states **100 rows /
   call**; that does **not** confirm US row caps or multi-page APIs.
2. **Maximum historical depth** KIS will serve for these TRs (1y/3y/5y or
   listing-date limits) for KR or US.
3. **Account-level KIS rate / daily quotas** beyond FolioSentry’s conservative
   40/60 and 1.25s spacing (portal “per second” claims vary by account product).
4. **US `MODP` 0/1 semantics as attested finality or corporate-action proof**
   (MD04C5: example text exists; promotion evidence incomplete).
5. **Whether empty/short windows mean holiday, delist, permission, truncation,
   or history end** (§5 — must record `UNVERIFIED_COVERAGE`, never `COMPLETE`).
6. **Provider observation timestamp / close finality / correction feeds** for
   stored bars (MD04B blockers remain; PARTIAL stays).
7. **Cross-host or multi-app shared budget** with other KIS clients on the same
   App Key (FolioSentry coordinates one MiniPC user state file only).
8. **Root cause of SIG03 browser login session FAIL→relogin** (§8) — idle
   timeout is a hypothesis only.

Any MD08 probe that measures provider row/depth/quota behavior requires
**explicit live-KIS approval**, counts-only logging, and must not raise
production caps by itself.

---

## 3. Feasibility: 1 / 3 / 5 year history

### Windowing model
Backfill walks contiguous windows bounded by:
- app **≤100 calendar days** per `fetch_daily`, and
- for KR, official example **≤100 rows / GET** (prefer conservative spans so a
  full trading calendar cannot exceed 100 sessions without a verified calendar).

RAW only; reuse `fetch_daily` + `insert_reference_daily_batch`.

### Planning estimates (not guaranteed call volume or completeness)
The **4 / 11 / 19** GET figures below are **planning estimates** under the
assumption of **exactly one HTTP GET per planned window** and
`ceil(calendar_days / 100)` windows. They are **not**:
- measured live call counts,
- guarantees of provider coverage or completeness,
- inclusive of token POSTs, MD05/MD06 contention, retries, or conflict stops,
- adjusted for KR row-cap truncation (which may force **more** windows).

| Target depth | Calendar days | Planning estimate: windows / instrument |
|--------------|---------------|-----------------------------------------|
| 1y | ~365 | **~4** |
| 3y | ~1095 | **~11** |
| 5y | ~1825 | **~19** |

Trading-day counts are lower (~250/y) but **do not automatically reduce** HTTP
calls under a calendar-window planner. Actual returned bars remain unverified
coverage (`UNVERIFIED_COVERAGE`).

### Call volume vs shared budget (order-of-magnitude planning only)

| Scope | 1y (est.) | 3y (est.) | 5y (est.) |
|-------|-----------|-----------|-----------|
| 1 instrument | ~4 | ~11 | ~19 |
| 2 instruments (pilot: 005930 + AAPL) | ~8 | ~22 | ~38 |
| 15 instruments | ~60 | ~165 | ~285 (**multi-day** under cap 40) |

Caps stay **auto 40 / manual 60** per rolling 24h. A quiet-day fit for large
jobs is **not** promised; durable multi-day resume is mandatory whenever
remaining budget after MD06 reservation is insufficient.

Minimum wall time ≈ `(N_quotes − 1) × 1.25s` plus DB work; usually not the
binding constraint versus the 24h budget and MD06 reservation.

### Dedupe + incremental storage
- Reuse existing reference insert: identical bar → `unchanged`; divergent OHLCV
  → `PRICE_BAR_CONFLICT_NEEDS_REVIEW`, **stop that instrument** (no silent
  overwrite).
- Incremental cursor = earliest already-stored RAW session date (or explicit
  owner target start); next window ends just before that cursor (or fills the
  oldest missing span). Overlap of 0–1 day is acceptable because of NOOP.
- Never delete MD06 attempt markers or rewrite PARTIAL→FINAL in MD08.
- ADJUSTED acquisition stays out of scope unless a later design separates stores.

Coverage claims remain forbidden: stored row count ≠ complete trading calendar.

### First live pilot (when separately approved — not this PR)
- Instruments: **005930** and **AAPL** only.
- Depth: **1Y only**.
- **3Y / 5Y** (or additional instruments) require **separate explicit user
  approval** after 1Y pilot review. No automatic depth escalation.

---

## 4. MD06D priority, mutual exclusion, locks, budget, pause/resume

### Priority rule (hard)
**Scheduled MD06 reference collection always wins.** MD08 long-history work
must yield budget, locks, and wall-clock to MD06.

### Timezones vs timer schedule (do not conflate)
| Concept | Meaning |
|---------|---------|
| MD06 **collection window** | Market-local Tue–Sat **06:00–12:00** (`Asia/Seoul` for KR, `America/New_York` for US, DST-aware) |
| Host **systemd timers** | Fire at market-local 07:00; wall clock on MiniPC is typically **Asia/Seoul**, so US 07:00 ET ≈ **21:00 KST** |
| MD08 idle rule | Do not start/continue MD08 for a market while that market’s MD06 window is open, while the collect service/timer for that market is active, or while `md06-collector.lock` is held |

MD08 scheduling logic must reason in **market-local** terms for window
exclusion, and separately account for **KST-facing timer fire times** when
estimating upcoming MD06 consumption — never assume US collect is “morning KST”.

### Dynamic budget reservation (keep caps 40/60)
Before starting or continuing an MD08 slice, compute a **reserved headroom**
from live inputs (not a fixed magic number alone):

1. Rolling 24h shared **request ledger** (current used slots).
2. Upcoming / in-window **scheduled KR and US MD06 jobs** (timer next-run +
   whether today is in each market’s collect weekday window).
3. **Actual MD06 target count** per market (active tracked ≤15; fail-closed if
   over — same as MD06).
4. **Token-issue headroom**: if a new token may be required for MD06 (or MD08),
   reserve **≥2** slots for that issuance path; usable cached token still needs
   ≥1 quote slot.

MD08 may only spend `remaining = cap − used − reserved_for_md06_and_token`
(and must leave MD06 able to complete). Exact reservation formula is an MD08B
implementation detail; policy is **dynamic + fail closed**, caps unchanged at
**40 auto / 60 manual**.

### Mutual exclusion + lock order
MD08 and MD06 must **not** start simultaneously.

Recommended lock / gate order (design):

1. Inspect host schedule / timer activity (read-only).
2. Acquire **`md06-collector.lock`** non-blocking **or** observe it held → if
   MD06 holds it or window active, MD08 **pauses** (MD08 never steals this lock
   to run collect).
3. Acquire **MD08 job lock** (separate durable lock file).
4. Under MD08 lock: re-check market window, schedule, and that MD06 lock is free.
5. For each HTTP attempt: enter **`KisSharedState` flock** via `call_quote`
   only (same path as MD05/MD06).
6. Release KIS flock after the attempt; keep MD08 job lock across the slice as
   designed; never hold KIS flock across long sleeps (same TOCTOU rationale as
   MD06D).

MD08 must **not** reserve or delete MD06 per-date attempt markers. Default
**deny new token issue** for MD08 unless a distinct owner flag is approved.

### Immediate pre-HTTP revalidation
Immediately before every real outbound HTTP (token or quote), under the KIS
flock path already used by `call_quote`, revalidate:

- remaining rolling-24h budget vs reservation,
- quote spacing (`MIN_QUOTE_GAP`),
- token usability / issue-gap / allow_new_token,
- MD08 job still authorized and not cancelled,
- wall-clock still outside that market’s MD06 collect window.

Stale “start of job” budget math is insufficient. On any failure → **pause**,
persist progress, exit without burning MD06 markers. No thrashing retry loops.

### Pause / resume durability + crash semantics
Private host files (0700/0600), counts-only JSON, no OHLCV/secrets, e.g.:

- `md08-job.json` — job id, owner approval id, instrument list, target depth
  (`1Y` pilot), state `PENDING|RUNNING|PAUSED|FAILED|COMPLETE|COVERAGE_UNVERIFIED_STOP`
- `md08-progress-{instrument_id}.json` — next window bounds, windows done,
  inserted / unchanged / conflict counts, last pause reason code,
  `UNVERIFIED_COVERAGE` flags

**Atomic write:** write temp → `fsync` → rename into place (or equivalent
durable replace). Progress file updates occur **only after** the corresponding
DB transaction for that window has **committed**. Ordering:

1. HTTP fetch (already budget-gated)
2. DB insert batch + caller commit
3. Then atomic progress advance to the next window

**Crash recovery:** if progress was not advanced, resume **idempotently
reprocesses the same window**. Duplicate HTTP for that window is possible;
bounds:

- same-window re-fetch allowed only under explicit resume policy,
- still subject to 1.25s spacing + 40/60 budget + MD06 reservation,
- insert NOOP/conflict semantics make duplicate bars safe when identical,
- do not auto-loop unbounded retries on hard transport/auth errors — pause
  with a reason code.

### Failure table
| Condition | Action |
|-----------|--------|
| `TOKEN_NOT_READY_*` / rate limit / cap / reservation shortfall | pause; persist; no MD06 marker burn |
| Insert conflict / identity mismatch | fail instrument; keep prior bars; human review |
| Transport/auth hard error | stop job; no automatic infinite replay |
| Empty/short/100-row-cap ambiguous reply | §5 — **not** COMPLETE |

---

## 5. Per-instrument scope, empty replies, quality, owner approval

### Scope
- **Only active tracked instruments** the owner explicitly selects.
- **First live pilot:** `005930` + `AAPL`, **1Y only** (§3). 15-instrument /
  3Y / 5Y are stress or later-approval cases, not defaults.
- Market/exchange/symbol/currency from DB identity only; no free-typed KIS calls.

### Empty / short responses ≠ history end
An empty `output2`, fewer bars than the requested window’s weekdays, or a KR
reply of exactly **100** rows with a wider calendar intent must **never**:

- mark the instrument job `COMPLETE`, or
- claim proven history start / listing date / coverage end.

Record **`UNVERIFIED_COVERAGE`** (counts-only). Allowed bounded behaviors:

- **pause** for human review, or
- **bounded stop** with state `COVERAGE_UNVERIFIED_STOP` after an explicit
  policy limit (e.g. N consecutive empty older windows) — still **not** proof
  of history end.

Holidays, permissions, truncation, and delisting remain indistinguishable
without separate evidence (§2).

### Progress / quality surfaces (read-only UI later; design now)
Per instrument:
- target start/end, windows completed / remaining **estimate**
- stored RAW/PARTIAL count, oldest/newest session date
- last pause/fail reason **code** (no upstream body)
- conflict flag; `UNVERIFIED_COVERAGE` flag
- explicit labels: nonfinal, reference-only, coverage unverified

### Owner approval policy
| Gate | Intent |
|------|--------|
| Merge MD08 design | this Draft PR |
| Implement MD08 code (default OFF) | later PR |
| MiniPC deploy / bind mounts | later |
| Enable long-history **read** path | later |
| Enable **1Y pilot collect** for 005930 + AAPL | explicit |
| Enable 3Y / 5Y or more instruments | **separate** explicit approval |
| Allow new token during MD08 | independent, default no |
| Raise HTTP caps / shorten token gap | **out of policy** unless redesigned |
| Trade/alert from long history | forbidden |

No unattended enablement via merge alone.

---

## 6. SIG03 max-120 vs long replay compute

### Current bound
- Per-cutoff evaluation window: **rolling 90 calendar days** (SIG03A/B).
- Series input to replay/stats/API: **≤120 bars** (`MAX_INPUT_BARS`).
- SIG03D reports `stored_before_truncation` vs truncated analysis input.

Long MD08 storage **does not automatically** enlarge SIG03 compute. Extra older
bars increase `stored_before_truncation` and enable more historical cutoffs
**only inside** the 120-bar input slice (latest 120), unless a later SIG03E+
changes the bound.

### Keep rolling 90d eval (required)
MD08 must **not** redefine SIG02/SIG03 scoring windows. Research semantics stay:
retrospective RAW close-change, `reference_only`, `trade_signal=null`,
`alert_allowed=false`, `actual_backtest_eligible_evaluation_points=0` in SIG03A.

### Extension options (future, separate design/approval)
| Option | Idea | Risk |
|--------|------|------|
| A. Raise `MAX_INPUT_BARS` (e.g. 250/500) | more cutoffs / forward samples | CPU/latency on MiniPC; need hard compute budget + timeout |
| B. Chunked long replay | walk successive 120-bar snapshots with pinned cutoffs | complexity; must prove determinism / no look-ahead |
| C. Offline CLI research only | no API; owner runs bounded job | safest ops boundary |
| D. Keep 120 for online API; store long history for charts only | MD07 range expansion separate | chart UX vs research split |

Recommendation for post-MD08: **D then C**, then consider A/B with explicit
CPU budgets. Do not couple MD08 storage merge to SIG03 limit changes.

---

## 7. SIG03 COUNT / SELECT read-snapshot consistency

### Current behavior
`_load_backtest_snapshot` in `md07_reference_history.py`:

1. `COUNT(*)` matching RAW/PARTIAL/nonfinal filters
2. `SELECT … ORDER BY session_date DESC LIMIT 120`

Same SQLAlchemy `Session` / connection, but **not** a single-statement snapshot.
Under concurrent MD06 inserts (or future MD08 writes), `stored_before_truncation`
can disagree with the selected 120 rows.

### Required design (MD08B prerequisite — before long-history enablement)
**Prefer `COUNT(*) OVER()` on the same SQL snapshot before `LIMIT`**, e.g. one
statement / CTE that:

1. Filters RAW/PARTIAL/nonfinal / `session_date ≤ latest_allowed`,
2. Orders by `session_date DESC`,
3. Exposes window `COUNT(*) OVER()` as total matching rows for
   `stored_before_truncation`,
4. Applies `LIMIT 120` for analysis input,
5. Handles **empty** result sets explicitly (`total=0`, `truncated=false`,
   empty bar tuple — no divide-by-zero or null-total ambiguity).

Isolation-only double round-trips are a weaker fallback; document why if used.

### Tests (required with the MD08B prerequisite patch)
- Empty instrument / zero matching rows.
- Exactly 120 and 121 rows → truncation flag correctness.
- **PostgreSQL concurrent-insert** fixture: writer inserts newer/older PARTIAL
  rows during read; assert no
  `stored_before_truncation < replay_input_rows`, and selected rows are the
  latest 120 under that snapshot.

Track as **required MD08B prerequisite** (may land as its own tiny PR, but
must land before any MD08 live collect enablement). Not implemented in MD08A.

---

## 8. Auth session retention — future improvement record

Ops / browser evidence on `main@6564225` (SIG03 panel): **login session
FAIL → relogin PASS**. Per-request GET HTTP status **N/A**.

### Confirmed vs unconfirmed
| Item | Status |
|------|--------|
| Session FAIL then successful relogin during SIG03 browser acceptance | **Confirmed observation** |
| Root cause (idle 30m vs absolute 8h vs cookie/UI/network) | **`UNCONFIRMED`** |
| Hypothesis: 30-minute idle timeout during research UI reading | Plausible only — **not proven** |

Current AUTH contract (`docs/AUTH_DESIGN.md`, `auth.py`):
- absolute session TTL **8 hours**
- idle timeout **30 minutes**

Recorded as a **future AUTH improvement** (not MD08 scope): investigate cause
with instrumentation that does not log secrets; only then consider longer idle
TTL and/or soft keep-alive on authenticated GETs. Preserve absolute TTL /
CSRF / Secure cookie / single-owner rules; no JWT localStorage; no auth bypass;
separate explicit AUTH PR + browser re-acceptance.

Do not weaken lockout (5 failures / 15 minutes) while tuning retention.

---

## 9. Phased implementation plan

All phases default OFF. Each phase = its own PR / approval. **No phase implies
live KIS or deploy permission.**

### Phase MD08A — Design (this document)
- Contracts (incl. official KR ≤100 rows / call vs app ≤100 calendar days),
  unconfirmed list, planning estimates, MD06 mutual exclusion + dynamic
  reservation, progress durability, empty-reply policy, SIG03 bounds,
  COUNT/SELECT prerequisite, AUTH cause-unconfirmed note, AGENTS/ROADMAP sync.
- Deliverable: Draft PR, docs only.

### Phase MD08B — Offline scaffolding (no network) + **required** snapshot fix
Split for reviewability:
- **MD08B1:** Progress file schema (atomic write/fsync; post-commit advance) +
  pure planners (calendar/row-cap aware windows) + synthetic tests (window math,
  wait vs HTTP replay, `effective_cap` budget, dual-market MD06 deny, load-time
  pilot revalidation, peer-stop, ConflictFailureRef, empty/`UNVERIFIED_COVERAGE`).
  See `docs/MD08B1_LONG_HISTORY_PLANNER.md`.
- **MD08B2 (required before live collect):** SIG03 `COUNT(*) OVER()` snapshot
  consistency + empty + PostgreSQL concurrent-insert tests (§7).
- Still no MiniPC / KIS in either B1 or B2.

### Phase MD08C — Gated collector core
Split for reviewability:
- **MD08C1:** default-off **execution safety controller** (mutual exclusion,
  lock order/timeout, dual-market revalidation, under-flock pre-HTTP, durable
  HTTP intent, wait vs HTTP replay). No CLI/API wiring. See
  `docs/MD08C1_EXECUTION_SAFETY.md`. Verified control ≠ ops wiring.
- **MD08C2/C3:** CLI or owner-auth POST (TBD) behind independent flags, default
  `no`; RAW reference inserts; conflict fail-closed; synthetic transport CI
  until live approval.

### Phase MD08D — Owner UI progress (optional)
- Implemented as owner management UI (default OFF): capability / plan preview /
  status + blocked command surface. See `docs/MD08D_OWNER_HISTORY_MANAGEMENT.md`.
- Per-instrument progress/`UNVERIFIED_COVERAGE` labels; no auto poll of KIS.
- Chart range expansion beyond 90d is a **separate** MD07+ decision.

### Phase MD08E — Approved limited live backfill
- **Pilot only:** 005930 + AAPL, **1Y**, token-issue flag independent.
- Observe MD06D priority on live MiniPC; counts-only journals.
- 3Y/5Y or more symbols: separate approval after pilot review.
- Empty/short replies → `UNVERIFIED_COVERAGE`, never silent COMPLETE.

### Phase SIG03E+ (optional, after storage exists)
- Long-replay compute policy (options in §6); never auto-enable alerts.

Rollback mindset: disable flags, leave PARTIAL bars, preserve MD06 markers and
shared state; no destructive truncate as “fix”.

---

## 10. SIG03 deploy + browser acceptance evidence (ops `6564225`)

Recorded for AGENTS/ROADMAP synchronization (evidence only; not MD08 enablement):

| Marker | Result |
|--------|--------|
| `FOLIOSENTRY_SIG03_DEPLOY_ACTIVATE_PASS` | PASS |
| `FOLIOSENTRY_SIG03_BROWSER_ACCEPTANCE_PASS` | PASS |
| Ops git | `6564225` (`65642252bf36cdd5a160b024e3b4044d46f61c9d`) |
| Samsung (005930) | stored **62** / valid **60** / eval **3** |
| Apple (AAPL) | stored **63** / valid **62** / eval **4** |
| 1-day complete samples | **2 / 3** (research sample_status path; not strategy validation) |
| Login session | **FAIL → relogin PASS** (cause **UNCONFIRMED**; idle hypothesis only — §8) |
| Per-request GET HTTP | **N/A** |

Still: `reference_only`, no trade signals/alerts, quality02 PARTIAL bars,
MD06D markers preserved per prior ops notes. MD08 remains design-only.

---

## 11. Review summary (for Draft PR)

**Safe to merge as documentation:** separates app ≤100 calendar days from
official KR ≤100 rows/call; keeps US row/depth/continuation unconfirmed; labels
4/11/19 as planning estimates; MD06-first dynamic reservation + mutual
exclusion + pre-HTTP revalidation; durable progress; empty≠COMPLETE; SIG03
`COUNT(*) OVER()` as MD08B prerequisite; 1Y pilot scope; AUTH cause unconfirmed.

**Do not treat as authorization** for live backfill, cap changes, schema
migration, or SIG03 limit increases.

**Highest follow-up before any live MD08 collect:** MD08B planner + required
SIG03 snapshot consistency tests, then a default-off collector that cannot
start alongside MD06.
