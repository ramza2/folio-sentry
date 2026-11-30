# SIG-01A — Reference technical indicator engine

## Scope and safety boundary

This is an offline calculation core, not a strategy or a trading recommendation. It does not query KIS, read or mutate the database, expose API/UI endpoints, schedule jobs, publish signals, or place orders. Existing MD03 analysis eligibility remains false. MD06C and MD07 production are unchanged.

The caller must provide a single instrument's chronological stored KIS RAW, 1d, PARTIAL, nonfinal observations, with an explicit latest permissible market-local date. Maximum 90 observed rows, no duplicate or descending dates, no weekends, no future rows, valid positive OHLC and nonnegative integer volume. The caller must scope instrument identity and validate stored receipt/provenance before invoking the engine. A weekday is not proof of exchange trading. Coverage, provider finality and corporate actions are unknown; missing observations are not fabricated. No conversion between currencies, adjusted prices, or DEMO values.

## Calculation contract

Each output point corresponds to one observed input row. Periods count stored observations, not calendar days or certified consecutive exchange sessions. Missing warm-up values are null, not zero. All intermediate arithmetic uses Decimal precision 50, ROUND_HALF_EVEN, no display quantization; finite-window initialization can differ from longer-history chart systems.

| Indicator | Definition | Minimum observed rows |
|---|---|---:|
| SMA5 / SMA20 / SMA60 | trailing arithmetic mean of closes | 5 / 20 / 60 |
| EMA12 / EMA26 | SMA seed; alpha=2/(period+1) | 12 / 26 |
| RSI14 | Wilder smoothed average gains/losses over 14 changes; flat=50; only gains=100; only losses=0 | 15 |
| MACD | EMA12 - EMA26 | 26 |
| MACD signal / histogram | EMA9 of MACD, seeded by 9 valid MACD points; MACD minus signal | 34 |
| Bollinger bands | SMA20 +/- 2 population standard deviations of 20 closes | 20 |
| Volume SMA20 / ratio | inclusive 20-observation volume mean; current volume / mean, null if mean=0 | 20 |
| SMA5/20 cross | prev5 <= prev20 and current5 > current20 (UP); reverse (DOWN); otherwise NONE | 21 |

Cross events are descriptive arithmetic, not buy/sell signals. All outputs explicitly keep reference_only=true, analysis_eligible=false, signal_eligible=false, coverage_verified=false, finality_verified=false, corporate_actions_verified=false. No full-history guarantee: the existing collector requests 90 calendar days, potentially fewer than 60 trading observations.

## Tests and next steps

Synthetic known-value, flat/rising/falling, warm-up, recursive EMA/RSI, MACD, Bollinger, volume, crossing, prefix invariance, context independence and invalid-input tests. CI and separate merge approval required. Next SIG01B: integrate scoped stored history and strict DTO, independent display capability and chart UI, separately approved rollout with scheduler image pin update. Only after actual first KR/US collection acceptance and explicit reference-signal policy review consider SIG02. No live request, production changes, or automatic trading in this PR.
