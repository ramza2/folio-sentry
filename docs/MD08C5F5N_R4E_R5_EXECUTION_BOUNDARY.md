# MD08C5-F5N-R4-E-R5 — final execution boundary (OFF)

Reviewed parent: `0b8625b8adefaa1eedb529c8faf5b0eff39ac07f`.
Prior hosted CI 2,119 PASS (317 subtests), 366 focused F5N PASS and
historical PASS/HOLD evidence are retained. This is a development-only
candidate, not an authorization to transition or activate MD08.

## D01-R3 — all SQL and uncertain backend lifetime
- Receive and validate the absolute READY cap before opening libpq. Bind the
  actual PostgreSQL backend PID to the READY response by matching the driver
  identity to the fixed server query. Never infer a PID from a client PID.
- Route startup SQL, read-only statements, BEGIN, transaction-local cap,
  internal ACL/reload readback and COMMIT through a shared dispatch boundary.
  The 5s, 1s lock and 8s transaction ceilings are unchanged. Each statement
  receives a shorter cap derived from actual remaining time, read back from
  pg_settings, with pre/post checks and a margin. Nested guard statements
  tighten the active cap; the legacy SET LOCAL 5s cannot extend it.
- Late replies are not success. On uncertain failure, reap the exact client
  process and perform at most one independent read-only backend absence
  observation on the pinned cluster/start generation, using its own bounded
  worker. A missing READY PID, PID still present (including reuse), timeout,
  changed generation or uncertain worker reap blocks inverse and further SQL.
  No pg_cancel_backend/pg_terminate_backend, automatic reconnect or retry.
  The observation and worker reap fit inside the existing 2s handoff; never
  consume inverse or final reserves. A normal completed close requires an
  acknowledged closed connection and zero child exit status.

## D03-R2-R2 — independent authority at final publication
- Two stable root witness observations must match byte-equivalent canonical
  values AND full file metadata. Independently recompute authority after each
  read (real process/lock identities, pending state, durable reservation,
  phase, review/prearm and timing/refresh root pins).
- Recheck witness physical identity after the final recomputation; disappearance,
  replacement with identical bytes or changed inode/metadata fails closed.
  Both wall/monotonic clocks include the complete confirmation latency.
- Config publication retains the full independent witness & four root pin
  metadata seals, checks them again after the existing staged/current CAS and
  before rename, and consumes that seal once. The established owned intent,
  generation-bound reload and ACL COMMIT protection remain intact.

## D04-R3 — linked observation bytes and time
- New R5 measured-source purposes and R5-specific timing/refresh anchor names:
  old R3/R4 evidence is preserved, not promoted or overwritten.
- Require the archived link written_at to equal its observation timestamp
  (the reviewed refresh publisher uses one clock for both), rejecting a
  future timestamp or merely nonpreceding timestamp. Keep legacy projection
  fingerprint unchanged. Separately derive and bind the exact archived
  after-link byte digest.
- At quiet/arm, independently compare the stable live link bytes, generation
  and both timestamps to the root-pinned archive; re-read the current source
  and root pin to detect drift. Canonical-value equality alone is insufficient.

## Verification and continued HOLD
- 37 new synthetic fault injection tests + existing 366 F5N regression
  tests: 403/403 PASS on Python 3.12 and 3.13 (ACL-capable workspace temporary
  directory); no real PostgreSQL or Docker connection. The previous 2,119
  hosted CI passes are historical, not rerun locally.
- Existing 600s MD06 priority, one-shot reservation, 60s freshness,
  25+25+5 seconds reservation with 2s handoffs, PGDATA protection, root
  authority, owned inverse and default OFF remain. The new absence check
  and extra root reads must be included in independent real-path timing.
- Mock tests cannot prove PostgreSQL cancellation latency, operating system
  scheduling, filesystem/pin races outside the final observation points,
  or an atomic cross-resource commit. Any uncertain server/backend/ownership
  result remains HOLD. No real transition, root receipt/approval issuance,
  KIS call, token issuance, activation, evidence mutation or PR merge.
