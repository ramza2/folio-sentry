# SIG02B — reference trend assessment API/UI

## Scope
Expose the existing SIG02A offline engine through an owner-only, default-off capability on the stored reference history path. No KIS calls, schema changes, scheduler changes, alert delivery, trade signals, or eligibility promotion.

## Capability and routes
- Flag: `FOLIOSENTRY_SIG02_REFERENCE_ASSESSMENT_ENABLED=yes` (compose.sig02.yml, default `no`).
- Also requires MD07 reference history display (`FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED=yes`).
- `GET /api/v1/market-data/assessment-capabilities` → `{reference_assessment_enabled: bool}` (no-store).
- `GET /api/v1/tracked/{tracked_id}/reference-assessment` → latest-bar assessment from the same validated 90-calendar-day stored RAW/PARTIAL/nonfinal snapshot used by SIG01.

## Response contract
Always `policy_version=SIG02A_REFERENCE_V1`, `reference_only=true`, `analysis_eligible=false`, `signal_eligible=false`, `trade_signal=null`, `alert_allowed=false`, plus coverage/finality/corporate-action verified=false.

| Field | Notes |
| --- | --- |
| status | `UPWARD_BIAS` / `DOWNWARD_BIAS` / `MIXED` / `INSUFFICIENT_DATA` / `STALE_REFERENCE` |
| session_date | As-of observation date, or null when no point exists |
| end_date / input_start_date / input_rows | Cutoff and input window metadata |
| up_score / down_score | Nonnegative integer evidence counts, or null when insufficient/stale |
| reasons / cautions / blockers | Deterministic codes from SIG02A; never probabilities |

`INSUFFICIENT_DATA` and `STALE_REFERENCE` must keep scores null and reasons empty. Frontend must not invent fallback scores and must not present counts as win probability or BUY/SELL advice.

## UI
On the real-instrument reference chart: opt-in Korean trend status, optional scores only when present, judgment reasons, cautions, as-of date, and an insufficient/stale state. Instrument switches abort in-flight requests and clear stale panels. Existing SIG01 chart overlays remain independent.

## Deployment boundary
Merge, MiniPC rollout, display activation, and any future alert policy are separate approvals. Preserve MD05/MD07/SIG01 overlays and scheduler image pin coordination; do not enable alerts or change collection timers in this change.
