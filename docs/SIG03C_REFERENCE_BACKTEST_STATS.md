# SIG03C — reference backtest research stats

## Scope
Pure offline **research** statistics on top of a freshly recomputed **SIG03B** historical replay of one instrument's currently stored KIS RAW daily reference series. For every scored cutoff (`UPWARD_BIAS` / `DOWNWARD_BIAS` / `MIXED`), the module measures Decimal **close-change rates** at **1 / 5 / 10 / 20 observation steps** ahead.

This module does **not** accept caller-supplied assessments, call KIS, read/write the database, expose API/UI, issue trade signals, send alerts, or claim statistical significance / strategy validation success.

## Epistemic caveats (required)
- **Nonfinal RAW close-change research only** — not real fills, portfolio PnL, or strategy returns.
- No dividends, corporate-action adjustments, fees, or slippage.
- Horizons are **observation-index steps** in the chronological RAW series. **Trading-day / session completeness is unverified** (weekday gaps / holidays never asserted).
- Overlapping samples across nearby cutoffs and horizons are **non-independent**.
- Retrospective replay of currently stored past prices — same SIG03B contemporaneous-availability caveat.
- Evaluation inputs and future outcomes stay **separated**: forward returns never feed back into SIG02A scores.

## Policy `SIG03C_REFERENCE_BACKTEST_STATS_V1`
| Rule | Behavior |
| --- | --- |
| Replay source | Always call `replay_reference_history` on the original RAW series (SIG03B). No forged/mismatched assessments |
| Scored cutoffs only | `INSUFFICIENT_DATA` / `STALE_REFERENCE` excluded from forward stats |
| Horizons | `FORWARD_HORIZONS = (1, 5, 10, 20)` observation steps (aligned with SIG03A) |
| Change rate | `(future_close − entry_close) / entry_close` with Decimal prec 50, `ROUND_HALF_EVEN` |
| Incomplete | Missing future observation → counted in `incomplete_count`, **excluded** from mean/median/hit-rate |
| Zero samples | `mean_return` / `median_return` / `directional_hit_rate` = `null` |
| Groups | Per `UPWARD_BIAS` / `DOWNWARD_BIAS` / `MIXED`, plus `ALL_SCORED` comparison on the same horizon |
| Directional hit rate | UPWARD: `up_count / sample_count`; DOWNWARD: `down_count / sample_count`; **flat counted separately but included in the denominator**; MIXED and ALL_SCORED → `null` |
| Min sample threshold | `MIN_SAMPLE_THRESHOLD = 20` (caution only). `low_sample=true` and finding `LOW_SAMPLE` when `0 < sample_count < 20`. Never a significance test |
| Bounds | Same SIG03B `MAX_INPUT_BARS = 120`; structural defects → series `INVALID_SERIES`, empty scored cutoffs |
| Forbidden claims | `statistical_significance_claimed=false`, `strategy_validation_success_claimed=false` always |

## Safety flags (always)
`reference_only=true`, `analysis_eligible=false`, `signal_eligible=false`, `trade_signal=null`, `alert_allowed=false`, `retrospective_replay_only=true`, `contemporaneous_availability_verified=false`, `trading_day_completeness_verified=false`, `fills_or_strategy_pnl=false`, `dividends_fees_slippage_included=false`, `overlapping_samples_independent=false`.

Existing `analysis_eligible()` hard stop remains in the path.

## Non-goals
No DB migration, MiniPC ops, KIS calls/tokens, API/UI wiring, trade signals, alerts, new dependencies, main merge, or deploy in this step.

## Next
Optional later: owner-only research API/UI exposure of these stats (separate approval; still reference-only unless redesigned). Any live promotion / alert policy remains a separate human decision.
