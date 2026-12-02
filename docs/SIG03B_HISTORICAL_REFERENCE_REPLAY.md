# SIG03B — historical reference replay

## Scope
Pure offline **retrospective** research replay over one instrument's currently stored KIS RAW daily reference series. For every past observation date used as an evaluation cutoff, the engine feeds only bars inside the trailing max-90-calendar-day window into the existing **SIG02A** assessment (via SIG01 indicators). **SIG03A** structural diagnosis supplies series-level validity and the theoretical evaluation-point upper bound.

This module does **not** invent a new scoring algorithm, call KIS, read/write the database, expose API/UI, compute forward returns, issue trade signals, or send alerts.

## Epistemic caveat (required reading)
Replay answers: “If we re-run today’s SIG02A rules on the bars we **now** store up to date D, what would the assessment look like?”

It does **not** prove that those bars were available, final, uncorrected, or free of later corporate-action adjustments **at time D**. `contemporaneous_availability_verified=false` and `retrospective_replay_only=true` are fixed. Forward returns / performance stats are deferred to **SIG03C**.

## Policy `SIG03B_REFERENCE_REPLAY_V1`
| Rule | Behavior |
| --- | --- |
| Cutoff | Each structurally valid observation `session_date` ≤ caller `latest_allowed_date` |
| Input window | RAW bars in `[cutoff - 89d, cutoff]` (same 90-calendar-day bound as SIG03A/MD06) |
| Scoring | Delegate entirely to `assess_reference_trend` (SIG02A `MIN_ROWS=60`, required indicators, `MAX_CALENDAR_LAG=5`) |
| Structural fail-closed | Duplicate / reverse / weekend / future / abnormal OHLCV / non-RAW / contract violation → series `INVALID_SERIES`, **no points**, `successful_replay_count=0` |
| Insufficient / stale | Per-point status from SIG02A; **scores hidden** (`null` / empty reasons) |
| Bounds | Caller series ≤ `MAX_INPUT_BARS=120`; each cutoff window ≤ SIG01 `MAX_ROWS=90` |
| Determinism | Same inputs → same points; appending later bars must not change earlier cutoff results |

## Theoretical upper bound vs successful replay count
- `theoretical_evaluation_point_upper_bound` comes from **SIG03A** at the **series** cutoff: observation-count formula only (`valid_in_window - 60 + 1`), still **not** permission.
- `successful_replay_count` is the number of cutoffs whose SIG02A status is `MIXED` / `UPWARD_BIAS` / `DOWNWARD_BIAS`.
- These quantities measure different things. Rolling windows and out-of-window history (relative to the series cutoff) can make `successful_replay_count` larger than the single-cutoff theoretical bound. SIG03A `actual_backtest_eligible_evaluation_points` remains **0** — SIG03A safety contracts are unchanged.

## Per-point fields
`evaluation_date`, `status`, `input_count`, `up_score`, `down_score`, `reasons`, `cautions`, `blockers`, `policy_version` (`SIG03B_REFERENCE_REPLAY_V1`), `assessment_policy_version` (`SIG02A_REFERENCE_V1`).

## Safety flags (always)
Series and every point: `reference_only=true`, `analysis_eligible=false`, `signal_eligible=false`, `trade_signal=null`, `alert_allowed=false`, `contemporaneous_availability_verified=false`. Series also: `retrospective_replay_only=true`, `forward_returns_computed=false`.

Existing `analysis_eligible()` hard stop remains in the path; changing eligibility policy alone cannot authorize this module.

## Non-goals
No DB migration, MiniPC ops, KIS calls/tokens, API/UI wiring, trade signals, alerts, new dependencies, main merge, deploy, or SIG03C forward-return statistics in this step.

## Next
**SIG03C** = forward close-change / performance research statistics on top of replay cutoffs (`docs/SIG03C_REFERENCE_BACKTEST_STATS.md`; separate approval; still reference-only unless redesigned). Optional later: owner-only API/UI exposure of replay (not this PR).
