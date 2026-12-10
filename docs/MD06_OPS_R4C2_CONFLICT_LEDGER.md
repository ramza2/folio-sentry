# MD06-OPS-R4C2 — 충돌 원본 및 정정 감사 이력 (격리 후보)

Base main 33288155, CI #491 SUCCESS. R4C1 remains isolated and no live
collector is wired. This PR adds an Alembic revision 20261210_conflict01
after 20261123_quality02. Production application/rollback not authorized.

## Storage and resolution
- price_bar_conflict: FK to existing bar; original and incoming exact
  NUMERIC OHLCV, original receipt, candidate receipt, detection timestamp.
  Dedup exact value pair + parent id + original receipt; first detection
  retained. No raw API reply, account, credentials or private data in logs.
  Changed fields derived from stored pair; no independent mutable field list.
- price_bar_conflict_resolution: at most one append-only decision per
  conflict, unique approval UUID, evidence SHA256, resolved timestamp;
  absence means pending. KEEP_EXISTING or CORRECTED. Original and candidate
  snapshots retained regardless of decision. DB checks and triggers reject
  ordinary UPDATE/DELETE/TRUNCATE of audit tables; DB owner can bypass them.
- Candidate ingestion uses same savepoint for normal price INSERT and audit
  INSERT. Any ledger failure rolls back both. No implicit correction.
- Resolution default OFF; isolated URL/env/current DB/current and session user
  plus schema guard. Explicit confirmation, approval UUID and evidence digest
  required. These are caller assertions, not a verified owner session or
  proof of market-data accuracy. R4C3 must bind approval to authenticated
  user, exact conflict and selected evidence before actual activation.
- Lock instrument then price row. Recheck old receipt and exact values,
  deny stale baseline, reused approval, competing unresolved candidates,
  correction on a bar with existing MD04 quality evidence, or non-increasing
  corrected receipt. Explicit KEEP first for competing pending candidates.
  Exact resolution replay is a NOOP. Only CORRECTED changes existing OHLCV
  and receipt to the previously captured candidate; always PARTIAL/nonfinal,
  no provider observation timestamp. Price update and audit INSERT share a
  savepoint; caller owns outer transaction. No source verification claim.
- Repeated observations of an already reviewed exact pair return its existing
  conflict ID; this does not reopen or automatically resolve other candidates.
  Pending vs reviewed display and scheduler counters belong to R4C3.
  This is not a complete audit/security boundary against arbitrary DB-owner
  SQL. No API/CLI/scheduler wiring, no new production grant or migration.

## CI
Existing version-pinned isolated integrations run on quality02 unchanged,
then upgrade to new Alembic head and execute dedicated synthetic R4C2 tests.
Workflow changed => full CI required. Required new markers:
FOLIOSENTRY_MD06_R4C2_CONFLICT_LEDGER_RESOLUTION_PASS
FOLIOSENTRY_MD06_R4C2_ISOLATED_ROLLBACK_PASS
CI evidence pending; no concurrent multi-connection race proof claimed.

## Remaining
R4C3: migration/schema readiness contract, scheduler status/counters and
compatibility, durable unresolved status in owner UI, analysis gating and
authenticated approval/evidence contract, runtime and concurrent validation.
Do NOT apply this migration alone to MiniPC: current MD06 schema allowlist
does not accept new revision. Deployment, targeted backup/rollback plan,
existing real conflict correction, further live KIS calls require separate
approval. No new schema applied to operating DB. MD08 stays held.
