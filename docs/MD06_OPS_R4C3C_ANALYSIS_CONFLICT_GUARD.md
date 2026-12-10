# MD06-OPS-R4C3-C — reference analysis conflict guard

Base 7cfff0fa (PR #83, main CI #497 SUCCESS). No operating deployment,
migration, real price correction, KIS request, or activation.

## Admission and snapshot
- New revision conflict01: automatically require the conflict check on every
  stored history, SIG01 indicators, SIG02 trend and SIG03 backtest request.
  No environment bypass; query ledger and resolution tables even for empty
  selected input. Missing table, unknown revision, DB failure -> 503.
- Known pre-ledger revisions pricebar01/quality01/quality02 preserve existing
  reference analysis, only when neither visible nor public conflict table
  exists. Chart reports LEGACY_LEDGER_UNAVAILABLE, not "no conflicts."
- PostgreSQL: each fresh session executes SET TRANSACTION ISOLATION LEVEL
  REPEATABLE READ READ ONLY as its first statement. Revision, tracked identity,
  selected prices, receipt/row metadata and pending conflict dates all share
  the same transaction snapshot. No DML or provider I/O. Existing SIG03
  COUNT(*) OVER() before LIMIT remains intact. SQLite is synthetic test-only.
- Pending = no matching immutable resolution row. Includes stale pending
  candidates; excludes resolved candidates, without promoting price finality.
  Check by actual price_bar UUID, not ticker string, and deduplicate dates.
  All flags for signal eligibility, alerts and verified finality stay false.
- MD07 30/90 days: return original stored bars with conflict_review_status
  (REVIEW_REQUIRED / NO_PENDING_CONFLICTS / LEGACY_LEDGER_UNAVAILABLE) and
  conflict_dates (sorted unique selected dates). Existing values are not
  dropped or changed; no price validation claim.
- SIG01 always uses full 90-day input even for 30-day display. SIG02 90 days.
  SIG03 latest at most 120 selected RAW PARTIAL rows, including warm-up,
  regardless of 90-day evaluation period. If any selected row has pending
  conflict, return static HTTP 409 REFERENCE_PRICE_CONFLICT_REVIEW_REQUIRED
  before calling any calculation, readiness, score, replay or stats helper.
  Do not silently drop a bar, interpolate, substitute, emit partial scores,
  or include evaluations. Other instruments and rows outside actual input
  are not blocked. Once resolved, existing quality/readiness gates still apply.
- Snapshot is point-in-time, not a guarantee no later conflict can be
  committed. Refresh required for new state; separate requests may observe
  different valid snapshots. No future trade execution or alert authorization.

## Minimal chart compatibility (R4C3-D full management UI remains)
Frontend accepts old exact history format or new exact pair of conflict
fields, validates status/dates/row membership/order, rejects contradictory
successful indicator payload. Missing fields from old backend mean unknown.
All three analysis adapters recognize exact 409 code with static Korean
message. SIG01 blocked -> separately fetch DB-only raw reference chart,
preserve error and suppress overlays; no KIS request or fabricated data.
Mark affected candle column, tooltip, date selector and detail, show explicit
warning. Suppress cached trend/backtest panels if chart reports pending or
full 90-day indicator admission was denied. Results are per-request snapshots;
not a live push invalidation scheme. New backend adds fields that older
strict frontend will reject: paired deployment required. No redesign.

## Verification
- SQLite synthetic owner HTTP tests: conflict dates, multiple candidates,
  unrelated instrument, 30-day display/90-day input, latest 120 boundary,
  resolved candidates, missing table and guard failure, no computation calls
  on denial; existing tests remain.
- Frontend strict metadata, contradictory indicator response, all three
  static 409 adapters, existing legacy contracts; typecheck/build.
- PostgreSQL CI legacy read compatibility + real read-only repeatable-read
  transaction, independent writer committed between actual history bar read
  and conflict lookup; pre-insert snapshot, pending snapshot, concurrent
  correction (old price + old pending), subsequent corrected clean snapshot;
  all three analysis routes denied before correction and available afterward.
  Fresh synthetic instrument only; immutable committed fixtures remain until
  disposable CI service teardown. No trigger bypass or shared resource cleanup.
- Required markers:
  FOLIOSENTRY_MD06_R4C3C_LEGACY_READ_COMPATIBILITY_PASS
  FOLIOSENTRY_MD06_R4C3C_REPEATABLE_READ_CONFLICT_SNAPSHOT_PASS
  FOLIOSENTRY_MD06_R4C3C_ANALYSIS_BLOCK_AND_RESOLUTION_PASS

CI pending. Browser acceptance, conflict management UI, integrated activation
review and actual deployment remain separate. Prior R4C3-A/B live holds and
MD08 hold unchanged. No new schema migration or dependency.
