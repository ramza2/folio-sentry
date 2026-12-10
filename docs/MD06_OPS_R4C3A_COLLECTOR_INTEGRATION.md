# MD06-OPS-R4C3-A — collector/DB/protocol integration, live HOLD

Base main bf49700b (PR #81, CI #493 SUCCESS). No MiniPC mutation, migration,
new live KIS call, token issue, repair, deployment, or main merge authorized.

## Scope
- Existing strict reference path remains default; accepts old allowed revisions
  and additive conflict01. New revision preflight checks both audit tables.
  Ledger mode requires conflict01 plus the existing exact isolated R4C2 CI
  DB/session/env gate before any provider/attempt marker.
- `store_batch(..., conflict_mode=True)` uses the R4C2 ledger repository inside
  the existing tracked/instrument lock + caller-owned committed transaction.
  Keep strict storage default, rollback on fatal errors; no automatic repair.
- `run_collection` keeps the exact legacy five-tuple by default. Explicit
  candidate mode returns a sixth conflict count on all normal/early/fatal paths.
  Count observed conflicting rows (including repeated or previously resolved
  exact pairs), NOT new unique ledger rows or outstanding reviews. Validate
  ledger receipt counts against fetched batch; continue to later targets on
  ordinary conflicts; stop on fatal errors, retain committed earlier counts.
  Same market windows, pacing, request/token caps, marker/lock and retry policy.
- CLI requests via FOLIOSENTRY_MD06_CONFLICT_LEDGER_ENABLED=yes are denied
  **before DB/credentials/network** by MD06_CONFLICT_LEDGER_LIVE_ACTIVATED=False.
  Even changing that constant alone cannot enable production storage: R4C2
  exact isolated DB guard is retained. No Compose flag, operator config change,
  host unit or MD08 activation change in this PR.
- Host wrapper: old result/diagnostic line and old counts JSON unchanged.
  Optional trailing CONFLICTS=n only for candidate mode. COMPLETE_WITH_CONFLICTS
  requires a positive bounded count and zero exit; COMPLETE requires zero if
  extended; STOPPED_ON_ERROR retains nonzero exit and optional safe diagnostic.
  Check bounds (<=15 targets, <=90 calendar days/target, empty response count);
  inconsistent/unknown output -> REVIEW_REQUIRED, no raw output. Existing
  status JSON keys unchanged; optional counts.conflicts only on extended result.
  No new config keys or live flag injected by wrapper. Existing MD08 projection
  parser accepts JSON and is regression-tested for both forms; this is not
  proof of MD08 operational readiness. MD08 remains blocked.
- PostgreSQL-only model check DDL is conditional for SQLite unit fixtures;
  Alembic migration and PostgreSQL constraints unchanged.

## Verification
- Offline tests cover repeat conflict, continue, later fatal, no retry, invalid
  ledger receipts, early status and hard live gate; host strict parser, legacy
  format, diagnostics, exit-code checks and status JSON projection contract.
- CI old-schema check (quality02), new-schema check and real multi-connection
  tests on conflict01: two concurrent actual store_batch calls -> one new row
  and one unique ledger, second idempotent duplicate; two concurrent synthetic
  identical resolution approvals -> exactly one correction and one replay.
  Guard CI DB identity, job flag, bounded statement/lock timeouts and workers.
  Previous MD08C3 fixtures are not deleted. Committed append-only synthetic
  rows remain only until final ephemeral CI PostgreSQL service teardown;
  no trigger disabling, shared resource deletion or operating data.
- Required markers:
  FOLIOSENTRY_MD06_R4C3A_LEGACY_SCHEMA_GUARD_PASS
  FOLIOSENTRY_MD06_R4C3A_CONCURRENT_COLLECTOR_LEDGER_PASS
  FOLIOSENTRY_MD06_R4C3A_CONCURRENT_RESOLUTION_PASS
- CI pending until verified. No operational collection PASS claimed.

## Next
R4C3-B authenticated owner API + server-bound approval/evidence; C analysis
safety (same-snapshot unresolved-conflict check, all affected reference outputs);
D UI; E integrated regression, live admission review, MD08 consumer semantics
and deployment/rollback compatibility (including old image/schema mismatch).
No production activation until all prerequisites and separate approval.
