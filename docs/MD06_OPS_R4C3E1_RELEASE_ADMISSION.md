# MD06-OPS-R4C3-E1 — release admission candidate and integrated chain

Base 236fde7f (PR #85, main CI #501 SUCCESS). Development only; no operating
approval manifest, deployment, migration, KIS request, manual collection,
price correction, timer change or operating backup performed.

## Activation contract

Optional compose.md06-conflict.yml, never loaded by default. Explicit single
uvicorn worker, existing MD05 non-root UID/GID and security controls retained.
Three flags default no. Review GET is separately owner-authorized by the
existing read flag and exact conflict schema. Collection and resolution use
different manifest permissions, in addition to their respective flags.
Neither a flag nor a revision stamp alone is admission.

The exact fixed in-container path is /run/md06-release/admission.json.
The host file is NOT created or shipped in this PR. For a future separately
approved release, it must be a runtime-UID-owned regular file, mode 0400,
read-only bind mount (no automatic host path creation), <=1024 bytes, exact
JSON keys contract/revision/collection/resolution; contract MD06_R4C3E1,
revision 20261210_conflict01, both permissions strict booleans. No symlinks,
duplicate JSON keys, unknown scope or extra fields. This is a change-control
boundary, not protection against the host administrator or DB owner.
CI flags must not coexist with production admission. DB URL must be
postgresql, db:5432, database folio, role folio; actual current_database,
current_user and session_user must all match. Verify exact revision, public
relation visibility, origin replication role and four enabled append-only
audit triggers bound to the expected public trigger function. Does not
cryptographically attest trigger function contents or database identity.
Release write transactions have bounded SQL statement/lock timeouts.

Collection admission is checked before engine/KIS credentials, before provider
creation/each fetch and within every storage transaction. Existing collection
window, shared token policy, quota, markers, no retry, strict MD03/MD08 storage
and diagnostics remain. Conflict-enabled scheduler inherits backend container
environment; existing schedule config keys and host result contract remain.
If explicit conflict mode is requested but admission is missing, no fallback
to strict collection. Standalone read-only preflight
python -m app.md06_release_admission --check-collection performs no KIS
request, marker mutation, or DB write.

Resolution requires read capability, secure cookie, no HTTP dev, exact PID1
API process, separate flag and manifest scope, plus DB admission. The
capabilities route only advertises live resolution if the guard succeeds.
Actual preview and resolution independently recheck admission and owner
session; existing 300s session-bound approval and atomic immutable audit
remain. Single-worker PID1 constraint avoids cross-worker approval routing;
restart/recreate loses pending approvals, requiring fresh review. No raw
evidence persisted; hash is owner acknowledgement, not independent evidence.
Quality evidence writer now locks/refetches the same price row as correction;
existing evidence still blocks correction. Full concurrent evidence/correction
proof is a remaining rehearsal item. No arbitrary OHLCV or finality promotion.

## Integrated CI

- Unit tests: malformed/duplicate/oversized manifest, wrong mode/owner,
  writable mount/symlink, flags alone, distinct scopes, worker PID, HTTP dev,
  mixed CI mode, nonproduction URL. File mount stat is mocked in unit tests.
- Compose config JSON: three default-off flags, single worker, UID/GID,
  secure cookie, read-only mount and create_host_path false; no service start.
- Real disposable folio_ci PostgreSQL: inspect release schema and triggers;
  real collector target selection and short transactions with synthetic
  provider; mixed batch (1 new, 1 unchanged, 1 conflict), second instrument
  inserted, same-day marker blocks repeat; authenticated owner HTTP list and
  chart; three analyses blocked for conflict instrument, clean instrument
  remains available; explicit approval and correction via isolated CI path;
  corrected chart and analysis available, next-day collection unchanged.
  No live admission or real provider; temporary private state directory
  removed; immutable synthetic DB records remain only until CI teardown.
- Existing tests remain; full CI required. Markers:
  FOLIOSENTRY_MD06_R4C3E1_DEFAULT_OFF_COMPOSE_PASS
  FOLIOSENTRY_MD06_R4C3E1_AUDIT_SCHEMA_GUARD_PASS
  FOLIOSENTRY_MD06_R4C3E1_COLLECTOR_CONTINUITY_PASS
  FOLIOSENTRY_MD06_R4C3E1_COLLECTION_OWNER_ANALYSIS_CHAIN_PASS
  FOLIOSENTRY_MD06_R4C3E1_NEXT_SCHEDULE_REPLAY_PASS

## R4C3-E2 — required before R4D

Do not activate E1 alone. Actual production-like disposable Docker rehearsal:
real read-only bind mount and UID/mode, PID1 uvicorn and HTTPS-cookie
configuration, production-shaped DB identity on an isolated private network,
positive and negative live admission, independent scopes, genuine PostgreSQL
migration from quality02 with existing rows preserved, single-worker approval
expiry/restart, evidence/correction locking, actual desktop/mobile browser
flow and chart refresh. Validate existing MD08 hold and scheduler/backup
compatibility; capture static results only. No existing containers, volumes,
credentials, data, ports or shared networks touched. Reuse existing tests and
only keep minimal evidence. No global Docker prune. If any rehearsal is
unavailable, record HOLD rather than PASS.

## R4D deployment sequence (proposal, not executable authorization)

1. Read-only inventory exact operating Git/image IDs, compose overlays,
   UID/GID, DB revision and owner, timer state, current marker/status hashes,
   free disk, available verified backup, rollback image and pin. Check actual
   running backend command and container mount characteristics. No secret
   values or raw prices printed.
2. Isolated build candidate Backend and Frontend from reviewed exact Git
   tree; compare image IDs, ensure health and contract. No production start.
   Reuse valid recent backup only if restoration point is appropriate;
   otherwise separately approved minimum necessary DB backup and isolated
   restore verification. Downgrade conflict01 forbidden: rollback must
   preserve immutable conflict audit, not blindly drop tables or restore
   a stale backup over committed prices.
3. Separately approve maintenance window, pause only collection timers,
   ensure no collection or backup active, keep prior images/configs and
   state. Apply additive migration once under approved plan, verify existing
   prices/auth/tracked rows preserved, new tables and triggers.
4. Paired Backend/Frontend deployment due strict history parser; review
   readiness, authentication, no unexpected requests or data changes.
   Activate collection and review only with separately approved manifest,
   exact image pin and flags; resolution remains false by default.
   Verify preflight, restore only previously active timers; no manual KIS run.
5. First scheduled collection must produce validated counts, preserve prior
   markers, continue normal inserts and record conflicts. Inspect summary
   and chart read-only. Actual correction requires separately approved scope
   plus explicit UI review of old/incoming/current values and evidence.
   Disable resolution again if appropriate. No automatic correction.
6. R5 scheduled verification for both markets, backup timer result, browser
   acceptance and cleanup. Resume MD08 only after documented MD06 result
   and separate review of remaining MD08 activation gates.

Rollback: before any new writes, stop only candidate services/timers if
required, restore previous image/config pins and evaluate schema compatibility.
After ledger or correction writes, no automatic destructive rollback.
Assess audit preservation and previous application compatibility; if restore
is necessary, obtain explicit approval with data-loss scope and a verified
recovery plan. Do not delete immutable ledger tables, disable triggers or
overwrite existing backups. R4D detailed commands require live preflight
evidence and separate approval. E1 does not assert production readiness.
