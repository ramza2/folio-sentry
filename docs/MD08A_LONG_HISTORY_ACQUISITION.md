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
`docs/MD03_PRICE_BAR_STORAGE.md`, `docs/SIG01A_REFERENCE_INDICATORS.md`,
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

---

## 1. Confirmed KIS KR/US daily contracts (in-repo)

These are **implemented FolioSentry contracts** backed by code and docs. They
are not a substitute for every upstream portal sentence.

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

1. **Provider hard max rows per KR/US daily response** beyond the app’s
   defensive 200-row reject (whether portal guarantees 100 trading days, 100
   calendar days, or another shape).
2. **Official pagination / continuation** for either daily endpoint (cursor,
   `NXT_*`, page index, “more” flag). FolioSentry has none today.
3. **Maximum historical depth** KIS will serve for these TRs (1y/3y/5y or
   listing-date limits).
4. **Account-level KIS rate / daily quotas** beyond FolioSentry’s conservative
   40/60 and 1.25s spacing (portal “per second” claims vary by account product).
5. **US `MODP` 0/1 semantics as attested finality or corporate-action proof**
   (MD04C5: example text exists; promotion evidence incomplete).
6. **Whether empty/short windows mean holiday, delist, permission, or truncation**.
7. **Provider observation timestamp / close finality / correction feeds** for
   stored bars (MD04B blockers remain; PARTIAL stays).
8. **Cross-host or multi-app shared budget** with other KIS clients on the same
   App Key (FolioSentry coordinates one MiniPC user state file only).

Any MD08 probe that measures (1)–(4) requires **explicit live-KIS approval**,
counts-only logging, and must not raise production caps by itself.

---

## 3. Feasibility: 1 / 3 / 5 year history

### Windowing model (design assumption from **confirmed** ≤100 calendar-day gate)
Backfill walks **contiguous calendar windows of at most 100 days**, newest-first
or oldest-gap-first (see §5), RAW only, reusing `fetch_daily` +
`insert_reference_daily_batch`.

Approximate **quote GETs per instrument** (ceiling of calendar days / 100),
ignoring token POST and ignoring MD06 overlap:

| Target depth | Calendar days | ≈ Windows / instrument |
|--------------|---------------|-------------------------|
| 1y | ~365 | **4** |
| 3y | ~1095 | **11** |
| 5y | ~1825 | **19** |

Trading-day counts are lower (~250/y) but **do not reduce HTTP calls** under the
current date-window API contract; empty/weekend spans still consume a window
request if requested that way. Actual returned bars remain unverified coverage.

### Call volume vs shared budget (order-of-magnitude)
Assume usable cached token (1 slot per quote) and auto-style discipline even for
a future opt-in backfill caller:

| Scope | 1y | 3y | 5y |
|-------|----|----|-----|
| 1 instrument | ~4 | ~11 | ~19 |
| 2 instruments (e.g. 005930 + AAPL) | ~8 | ~22 | ~38 |
| 15 instruments × 5y | ~285 | — | **multi-day** mandatory |

With **auto cap 40 / 24h** and MD06 consuming up to 15 quotes/market on collect
days (KR morning + US evening), a **5y × 2 instruments** job can fit in a single
quiet day **only if** MD06 runs leave enough residual slots and no token reissue
is required mid-job. **15 × 5y cannot** finish inside one 40-budget day without
raising caps (forbidden without separate policy approval) → durable multi-day
resume is mandatory for any non-trivial fleet.

Minimum wall time ≈ `(N_quotes - 1) × 1.25s` plus DB work; not the binding
constraint versus the 24h budget.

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

---

## 4. MD06D priority, shared lock, token, rate limit, pause/resume/failure

### Priority rule (hard)
**Scheduled MD06 reference collection always wins.** MD08 long-history work:

1. Must **not** run inside the market-local MD06 window (Tue–Sat 06:00–12:00)
   for that market, and should idle while KR/US collect timers/services are
   active or `md06-collector.lock` is held.
2. Must use the **same** `KisSharedState` flock / request ledger / token file as
   MD05/MD06 — no second cache.
3. Must **not** reserve or delete MD06 per-date attempt markers.
4. Must treat MD06D readiness semantics as authoritative: if only the 24h issue
   gap blocks, **defer or pause** the backfill; do not force issue; do not burn
   an MD06 day.
5. Default **deny new token issue** for MD08 unless a distinct owner flag is
   approved (mirror `FOLIOSENTRY_MD05_NEW_TOKEN_ISSUE_ALLOWED` / MD06 schedule
   `allow_new_token` pattern). Prefer waiting for a usable cached token.

### Shared lock / TOCTOU
- Take a **separate** durable MD08 job lock (not the MD06 marker). Still serialize
  behind KIS shared flock for every HTTP attempt via `call_quote`.
- Between readiness and `call_quote`, MD05 manual clicks can still consume
  quota (same residual TOCTOU as MD06D). MD08 must fail closed and **pause**
  (not auto-retry loops that thrash the budget).

### Rate / budget policy (design)
| Control | MD08 proposal |
|---------|----------------|
| Quote gap | keep **1.25s** |
| 24h cap | stay within existing 40/60; recommend a **lower reserved ceiling** for backfill (e.g. leave ≥15–20 slots for next MD06) — exact number is a later approval knob, not invented as a new hard provider limit |
| On `TOKEN_NOT_READY_*` / rate limit / cap | **pause** job, persist progress, exit non-zero without marker burn |
| On insert conflict / schema / identity mismatch | **fail instrument**, keep prior bars, require human review |
| On transport/auth hard error | stop job; no automatic replay of the failed window |
| Resume | reload durable progress; skip completed windows; never “retry forever” |

### Pause / resume durability (design shape)
Private host files (0700/0600), counts-only JSON, no OHLCV/secrets, e.g.:

- `md08-job.json` — job id, owner approval id, instrument list, target depth,
  state `PENDING|RUNNING|PAUSED|FAILED|COMPLETE`
- `md08-progress-{instrument_id}.json` — next window end, windows done, inserted /
  unchanged / conflict counts, last pause reason code

Exact paths/flags are implementation-phase decisions; content must stay
non-sensitive.

---

## 5. Per-instrument scope, progress, quality, owner approval

### Scope
- **Only active tracked instruments** the owner explicitly selects (not “all
  registered” by default). Start with 1–2 instruments; 15 is a hard ops stress
  case, not the default.
- Depth menu: `1Y` / `3Y` / `5Y` / custom calendar start (all capped by
  unconfirmed provider depth — stop cleanly on empty older windows).
- Market/exchange/symbol/currency from DB identity only; no free-typed KIS calls.

### Progress / quality surfaces (read-only UI later; design now)
Per instrument:
- target start/end, windows completed / remaining estimate
- stored RAW/PARTIAL count, oldest/newest session date
- last pause/fail reason **code** (no upstream body)
- conflict flag if review needed
- explicit labels: nonfinal, reference-only, coverage unverified

### Owner approval policy
Separate approvals, fail-closed defaults:

| Gate | Intent |
|------|--------|
| Merge MD08 design | this Draft PR |
| Implement MD08 code (default OFF) | later PR |
| MiniPC deploy / bind mounts | later |
| Enable long-history **read** path | later |
| Enable long-history **collect** for named instruments + depth | explicit |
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
can disagree with the selected 120 rows (count higher than any consistent view
of “latest 120”, or rare visibility skew depending on isolation).

Today’s volume is low; long history + concurrent collect makes this more likely.

### Design improvement (implementation later; no code here)
Prefer one of:

1. **Single-statement CTE / window**  
   `COUNT(*) OVER()` (or equivalent) on the same `ORDER BY session_date DESC
   LIMIT 120` result set for `replay_input_rows`, plus a separate total count
   **in the same snapshot transaction**.
2. **Explicit transaction isolation**  
   `REPEATABLE READ` or `SET TRANSACTION …` then COUNT + SELECT; document
   PostgreSQL behavior; still prefer (1) for one round-trip.
3. **Derive truncated flag from lengths**  
   If only latest 120 are needed for compute, set
   `input_truncated = (total_available > 120)` only when `total_available` was
   read under the same snapshot as the SELECT.

Acceptance tests: concurrent inserter fixture must not yield
`stored_before_truncation < replay_input_rows` or a selected set that is not the
latest 120 under that snapshot.

Out of scope for MD08A code; track as **SIG03D follow-up / MD08B read path**
item so long-history enablement does not ship without it.

---

## 8. Auth session retention — future improvement record

Ops / browser evidence on `main@6564225` (SIG03 panel): **login session
FAIL → relogin PASS**. Per-request GET HTTP status **N/A**.

Current AUTH contract (`docs/AUTH_DESIGN.md`, `auth.py`):
- absolute session TTL **8 hours**
- idle timeout **30 minutes**

Research UI (SIG01–03 panels, future MD08 progress) can outlast a 30-minute idle
window during reading/comparison, causing abrupt re-auth. This is recorded as a
**future AUTH improvement** (not MD08 scope):

- evaluate longer idle TTL and/or soft keep-alive on authenticated GETs
- preserve absolute TTL / CSRF / Secure cookie / single-owner rules
- no JWT localStorage; no auth bypass
- separate explicit AUTH PR + browser re-acceptance

Do not weaken lockout (5 failures / 15 minutes) while tuning retention.

---

## 9. Phased implementation plan

All phases default OFF. Each phase = its own PR / approval. **No phase implies
live KIS or deploy permission.**

### Phase MD08A — Design (this document)
- Contracts, unconfirmed list, feasibility, MD06D priority, SIG03 bounds,
  COUNT/SELECT plan, AUTH note, AGENTS/ROADMAP SIG03 evidence update.
- Deliverable: Draft PR, docs only.

### Phase MD08B — Offline scaffolding (no network)
- Progress file schema + pure planners (window split ≤100 calendar days).
- Synthetic tests for window math, pause reasons, budget reservation accounting
  **without** raising real caps.
- Optional SIG03 snapshot consistency patch (COUNT/SELECT) — preferred early.
- Still no MiniPC / KIS.

### Phase MD08C — Gated collector core
- CLI or owner-auth POST (TBD) behind independent flags, default `no`.
- Same shared state; MD06 window exclusion; durable pause/resume; RAW reference
  inserts only; conflict fail-closed.
- Synthetic transport CI only until live approval.

### Phase MD08D — Owner UI progress (optional)
- Per-instrument progress/quality labels; no auto poll of KIS; capability GET.
- Chart range expansion beyond 90d is a **separate** MD07+ decision.

### Phase MD08E — Approved limited live backfill
- Owner selects instruments + depth; token-issue flag independent.
- Observe MD06D priority on live MiniPC; counts-only journals.
- Stop conditions for empty older windows / conflicts.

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
| Login session | **FAIL → relogin PASS** (idle/retention friction; §8) |
| Per-request GET HTTP | **N/A** |

Still: `reference_only`, no trade signals/alerts, quality02 PARTIAL bars,
MD06D markers preserved per prior ops notes. MD08 remains design-only.

---

## 11. Review summary (for Draft PR)

**Safe to merge as documentation:** captures confirmed KIS/MD06/SIG03 contracts,
explicit unconfirmed gaps, multi-day budget math, MD06D-first scheduling, and
SIG03 120/90d preservation.

**Do not treat as authorization** for live backfill, cap changes, schema
migration, or SIG03 limit increases.

**Highest follow-up value before any live MD08 collect:** MD08B planner +
SIG03 COUNT/SELECT snapshot consistency, then a default-off collector that
refuses to run during MD06 windows.
