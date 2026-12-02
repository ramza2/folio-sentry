# SIG03A — reference data quality / analysis readiness

## Scope
Pure offline diagnostic for one instrument's stored KIS daily reference series. Distinguishes **total stored count** from **structurally valid observations** inside a 90-calendar-day analysis window. Does not call KIS, read or write the database, expose API/UI, issue trade signals, send alerts, or grant analysis eligibility.

## Policy `SIG03A_REFERENCE_V1`
Caller supplies `InstrumentIdentity`, `latest_allowed_date`, optional `expected_price_basis` (default `RAW`), and the full stored bar sequence.

| Check | Behavior |
| --- | --- |
| Reference contract | Require `KIS` / `1d` / `PARTIAL` / `is_final=false` / `source_observed_at=None` |
| Analysis window | `latest_allowed_date` back 90 calendar days; older bars count only toward `total_stored_count` |
| Min observations | Valid count ≥ 60 |
| Indicator warm-up | Same 60-observation floor as SIG01 SMA60 / SIG02 required inputs |
| Latest session / lag | Report latest valid session and calendar lag vs cutoff; lag > 5 → `STALE_REFERENCE` (heuristic, not exchange proof) |
| Order | Duplicates or non-increasing dates → `DUPLICATE_OR_REVERSE_ORDER`; excluded from valid |
| Future / weekend | Excluded with `FUTURE_TRADING_DAY` / `WEEKEND_SESSION` |
| OHLCV | Positive finite ≤8dp prices, OHLC consistency, nonnegative volume; else `ABNORMAL_OHLCV` |
| Currency / market / basis | Identity must match `KIS_MARKET`; bar basis must match expected; else `CURRENCY_MARKET_BASIS_MISMATCH` |
| Weekday gaps | Missing Mon–Fri between valid dates → `WEEKDAY_GAP_CALENDAR_UNVERIFIED`; **never** assert holiday completeness |
| Corporate actions / finality | Always unverified; RAW/PARTIAL/nonfinal only |

## Research-only sample sizes
After warm-up, report:
- `backtest_eligible_evaluation_points` = `max(0, valid_n - 60 + 1)`
- `forward_return_sample_counts` for horizons **1 / 5 / 10 / 20 observation steps** = `max(0, evaluation_points - horizon)`

These counts are diagnostic sample sizes only. They are **not** permission to run a live backtest, publish signals, or enable alerts.

## Safety flags (always)
`reference_only=true`, `analysis_eligible=false`, `signal_eligible=false`, `trade_signal=null`, `alert_allowed=false`, `coverage_verified=false`, `calendar_completeness_verified=false`, `finality_verified=false`, `corporate_actions_verified=false`, `quality_status=PARTIAL`, `is_final=false`.

Even `REFERENCE_DIAGNOSTIC_OK` keeps `BACKTEST_PERMISSION_NOT_GRANTED` and the shared quality blockers. Existing `analysis_eligible()` hard stop remains in the path.

## Synthetic fixtures
Fixed-clock tests include Samsung-like `005930` **60 stored / 59 valid** (insufficient) and Apple-like `AAPL` **62 / 62** (diagnostic OK, still non-authorizing), matching the shape of the first live collection evidence without using live secrets or production data.

## Non-goals
No DB migration, MiniPC ops access, KIS calls, token issue, API/UI wiring, trade signals, alerts, new dependencies, main merge, or deploy in this step. Future SIG03B may expose a default-off owner diagnostic endpoint after separate approval.
