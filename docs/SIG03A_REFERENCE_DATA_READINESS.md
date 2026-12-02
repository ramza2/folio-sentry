# SIG03A — reference data quality / analysis readiness

## Scope
Pure offline diagnostic for one instrument's stored KIS daily reference series. Distinguishes **total stored count** from **structurally valid observations** inside a requested 90-calendar-day analysis window, and separates **out-of-window exclusions** from **structural errors**. Does not call KIS, read or write the database, expose API/UI, issue trade signals, send alerts, or grant analysis eligibility.

`UnverifiedPriceBar` has **no instrument/currency metadata**. Same-instrument scope is the **caller's responsibility**. This module never marks instrument identity verified.

## Policy `SIG03A_REFERENCE_V1`
Aligned with SIG02A `MIN_ROWS=60` and `MAX_CALENDAR_LAG=5`. Caller supplies `InstrumentIdentity` (context only), `latest_allowed_date`, and the full stored bar sequence. **RAW-only**.

| Check | Behavior |
| --- | --- |
| Reference contract | Require `KIS` / `1d` / `PARTIAL` / `is_final=false` / `source_observed_at=None` |
| Requested window | `[latest_allowed_date - 89d, latest_allowed_date]`; reported as `requested_window_*` |
| Observation span | First/last **valid in-window** dates as `observation_span_*` (may be narrower) |
| Out-of-window | Structurally OK older bars → `OUT_OF_WINDOW_EXCLUDED` + `out_of_window_excluded_count` (not INVALID) |
| Structural errors | Dup / reverse / future / weekend / abnormal OHLCV / contract / non-RAW → prefer `INVALID_SERIES`; valid-count still reported; **actual** backtest samples = 0 |
| Min observations / warm-up | Valid count ≥ SIG02A `MIN_ROWS` (60) |
| SIG02 indicator contract | Latest required fields incl. defined `volume_ratio20`; zero-volume mean → noncomputable |
| Lag | Calendar lag vs cutoff; lag > SIG02A `MAX_CALENDAR_LAG` → `STALE_REFERENCE` |
| Weekday gaps | `WEEKDAY_GAP_CALENDAR_UNVERIFIED`; **never** assert holiday completeness |
| Corporate actions / finality | Always unverified; RAW/PARTIAL/nonfinal only |

## Sample-size reporting
- `theoretical_evaluation_point_upper_bound` / `theoretical_forward_return_sample_upper_bounds` for horizons **1 / 5 / 10 / 20** observation steps are **observation-count formulas only** (upper bounds).
- `actual_backtest_eligible_evaluation_points` and `actual_forward_return_sample_counts` stay **0** in SIG03A (structural invalid, insufficient/noncomputable, stale, or permission not granted).
- These counts are **not** permission to run a live backtest, publish signals, or enable alerts.

## Safety flags (always)
`reference_only=true`, `analysis_eligible=false`, `signal_eligible=false`, `trade_signal=null`, `alert_allowed=false`, `coverage_verified=false`, `calendar_completeness_verified=false`, `finality_verified=false`, `corporate_actions_verified=false`, `instrument_identity_verified=false`, `quality_status=PARTIAL`, `is_final=false`.

Even `REFERENCE_DIAGNOSTIC_OK` keeps `BACKTEST_PERMISSION_NOT_GRANTED` and `HISTORICAL_EVALUATION_ENGINE_PENDING`. Existing `analysis_eligible()` hard stop remains in the path.

## Synthetic fixtures
Fixed-clock tests include Samsung-like `005930` **60 stored / 59 in-window** via one normal bar outside the 90d window, a separate abnormal-OHLCV `INVALID_SERIES` case, and Apple-like `AAPL` **62 / 62** diagnostic OK (still non-authorizing).

## Next
**SIG03B** = offline **historical reference replay** (`docs/SIG03B_HISTORICAL_REFERENCE_REPLAY.md`): each past observation cutoff reuses SIG02A scoring over the trailing 90-calendar-day RAW window. Distinguishes this module’s theoretical upper bound from SIG03B `successful_replay_count`. SIG03A actual sample counts stay 0. Not API/UI exposure. Separate approval; still reference-only with trade/alert blocks unless explicitly redesigned later. Forward returns belong to SIG03C.

## Non-goals
No DB migration, MiniPC ops access, KIS calls, token issue, API/UI wiring, trade signals, alerts, new dependencies, main merge, or deploy in this step.
