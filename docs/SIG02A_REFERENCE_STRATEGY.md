# SIG02A — reference strategy research baseline

## Scope
This pure offline engine evaluates the latest observed stored reference bar using the existing SIG01 indicator engine. It does not issue BUY/SELL/HOLD instructions, send notifications, persist scores, query providers, expose endpoints or change the existing price-quality gate.

## Rule version SIG02A_REFERENCE_V1
Require at least 60 validated chronological observations and all required latest indicators (including a defined volume ratio). A calendar lag exceeding five days relative to the supplied latest permitted local date blocks scoring; this heuristic is not a trading calendar or coverage check. Nulls are never replaced with zero. The caller supplies the cutoff date; the engine recomputes indicators from the original series rather than accepting client scores.

| Rule | Weight | Family |
| --- | --- | --- |
| Strict SMA5 > SMA20 > SMA60 (reverse for down) | 2 | Trend |
| SMA5/20 crossing direction | 2 | Trend |
| MACD histogram sign | 1 | Momentum |
| 50 < RSI < 70 (30 < RSI < 50 for down) | 1 | Momentum |
| Close on respective side of Bollinger middle, within bands | 1 | Price position |
| Volume ratio >= 1.5 with close change in respective direction | 1 | Volume |

RSI >= 70 or <= 30 and prices outside Bollinger bands create caution codes, not reversal votes. Volume alone does not determine direction. Scores are separate nonnegative integer evidence counts (theoretical maximum eight per direction), not confidence percentages. Directional bias requires score >= 4, lead >= 2, and at least two distinct families. Otherwise MIXED (including neutral or conflicting observations). INSUFFICIENT_DATA and STALE_REFERENCE have no scores. Trend and crossover share one family; MACD and RSI also share one family. These groups are not statistically independent.

These are initial research defaults chosen for transparent deterministic tests, not optimized thresholds or backtested effectiveness. Missing sessions and corporate actions can materially affect every indicator. No implied future return.

## Quality gate
All results have reference_only=true, analysis_eligible=false, signal_eligible=false, trade_signal=null, alert_allowed=false. Existing analysis_eligible() hard stop is preserved; its future modification alone cannot enable this module. The engine supplies fixed blocker codes. No finality promotion or order path.

## Next steps
SIG02B exposes this engine through an owner-only, default-off assessment API/UI on stored reference history (`docs/SIG02B_REFERENCE_ASSESSMENT.md`) without enabling alerts or trade signals. Verify actual scheduled collection and chart acceptance; keep display activation and any future notifications as separate approvals, including freshness, coverage, correction/corporate-action handling, deduplication and backtesting. Trade-signal and alert activation remain separate decisions; no automated trading.
