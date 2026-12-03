# SIG03D — owner-only reference backtest research API/UI

## Scope
Expose SIG03A readiness + SIG03C research stats through an owner-only, default-off capability on the stored reference history path. Optional compact SIG03B scored-evaluation details. No KIS calls, schema changes, scheduler changes, alert delivery, trade signals, or eligibility promotion.

## Capability and routes
- Flag: `FOLIOSENTRY_SIG03_REFERENCE_BACKTEST_ENABLED=yes` (`compose.sig03.yml`, default `no`).
- Also requires MD07 reference history display (`FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED=yes`). SIG01/SIG02 panels remain independent.
- `GET /api/v1/market-data/backtest-capabilities` → `{reference_backtest_enabled: bool}` (no-store).
- `GET /api/v1/tracked/{tracked_id}/reference-backtest?include_evaluations=false|true` → readiness + backtest stats from one consistent stored snapshot (no-store).

## Snapshot rules
- SELECT only that instrument's stored KIS `RAW` / `PARTIAL` / `is_final=false` / `source_observed_at=NULL` daily bars with `session_date ≤` market-local yesterday.
- Hard bound **120** bars (SIG03B/C `MAX_INPUT_BARS`). If more exist, keep the **latest 120** and set `input_truncated=true` with `stored_before_truncation ≥ 121`.
- Compute SIG03A readiness and SIG03C stats on that same truncated tuple. SIG03C performs the single SIG03B replay (no second replay).
- Distinguish **90-calendar-day evaluation window** (`evaluation_window_*`, readiness valid/excluded counts) from **full replay input span/counts** (`replay_input_*`).
- SIG03A `actual_backtest_eligible_evaluation_points` stays **0**; research sample counts live only in SIG03C `stats`.
- Completed OK responses strip contradictory pre-completion codes (`FORWARD_RETURNS_NOT_COMPUTED`, `FORWARD_RETURNS_DEFERRED_TO_SIG03C`, `HISTORICAL_EVALUATION_ENGINE_PENDING`).
- Decimal research rates serialize as strings; `change_rate_unit=FRACTION` (not percent). Null rates must not be shown as `0%`.

## Response contract (high level)
Always `policy_version=SIG03D_REFERENCE_BACKTEST_API_V1`, nested SIG03A/SIG03C policy versions, and unconditional `reference_only=true`, `analysis_eligible=false`, `signal_eligible=false`, `trade_signal=null`, `alert_allowed=false`, plus the research caveats (`retrospective_replay_only`, nonfinal RAW, no fills/PnL, no dividends/fees/slippage, overlapping samples non-independent, no statistical-significance / strategy-validation claims).

`include_evaluations=true` returns scored cutoff `{evaluation_date,bias_status,up_score,down_score}` only (no OHLCV). Default `null`.

## UI
On the real-instrument reference chart: opt-in Korean backtest research panel with stored/valid/excluded counts, 90d analysis period, replay span, latest observation date, successful evaluation count, horizon 1/5/10/20 selector, UPWARD/DOWNWARD/MIXED/ALL_SCORED stats, sample/incomplete counts, mean/median change rates, directional hit rate, up/down/flat counts, and `NO_SAMPLES` / `LOW_SAMPLE` / `THRESHOLD_MET` labels. Instrument switch clears prior results immediately and aborts in-flight requests with tracked-id identity guard. Existing SIG01 overlays, SIG02 assessment, and 30/90d chart behavior stay intact.

## Deployment boundary
Merge, MiniPC rollout, display activation, and any future alert/trade policy are separate approvals. Preserve MD05/MD07/SIG01/SIG02 overlays and scheduler image pin coordination; do not enable alerts, change collection timers, migrate DB, or call KIS in this change.

## Prerequisite note
SIG03C PR #51 merged to `main@3fd3bc5` with hosted CI PASS before this API/UI work.
