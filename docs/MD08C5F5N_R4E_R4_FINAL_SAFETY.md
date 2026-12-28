# MD08C5-F5N-R4-E-R4 — final safety hardening (OFF)

This is a DB-only transition engine candidate, not a production approval.
The reviewed R3 head is `059dee04a010b58ef6f8a2fafc507a21f90f8cf4`.
Existing 2,080 hosted CI passes, historical PASS/HOLD and archived receipts
remain historical evidence; they are not rerun or reissued by this change.

## D01-R2 — absolute SQL deadlines
- Parent sends independent absolute wall/monotonic phase, transaction and
  request endpoints. Child rejects the legacy envelope, independently clamps
  phase and active transaction endpoints, and never extends either; a new
  request resets only its own cap. COMMIT acknowledgement ends the transaction.
- Preserve 5s per request, 1s lock timeout and 8s transaction ceilings. Before
  mutation/COMMIT, set a strictly bounded positive server statement timeout
  within the current smaller request/transaction/phase budget, independently
  read back its value and unit, repeat the phase/ownership guard, and reject
  if the remaining budget cannot cover that timeout plus the dispatch margin.
  The fixed setup/readback SQL is internal, not a new caller-controlled SQL API.
- Recheck ACL records at initial mutation and COMMIT; revalidate reload intent
  and authority before dispatch. Uncertain outcome remains HOLD; no retry.

## D03-R2-R1 — authority after root witness
- Root witness read is followed by independent revalidation of actual kernel
  locks, both current root pins, review/prearm state, process identity,
  boot/start, pending state and durable records; the second observation must
  equal the first. Both clocks reduce the remaining budget; child clamps from
  the pre-confirmation sample so confirmation latency cannot extend it.
- No mutation authority from a stale witness, released lock or replaced pin.

## D04-R2 — independent measured evidence
- Require new version-specific raw timing and refresh records and root pins,
  not a synthetic summary or replacement of R3 records.
- Check coherent ordered wall/monotonic samples for each path, adjacent and
  cumulative intervals, and the same-run cutoff; the 50ms capture-skew bound
  is not extra execution time. Reject cross-run clock mixing.
- Reuse the exact live MD06 link parser on archived bytes and require valid,
  timezone-aware written_at not preceding the observation. Verify raw before/
  after observations and generation/link identity.

## Verification and boundaries
- 191 existing focused tests retained plus 39 new fault-injection tests;
  230/230 focused on Python 3.12 and 3.13; 366/366 combined F5N tests
  on Python 3.12 with an ACL-capable workspace TMPDIR (default tmpfs
  lacks POSIX ACL support and reproduced the prior 29 environment errors).
  No live database, Docker or KIS.
- Existing 600s MD06 priority, 60s freshness, 25+25+5s budget including
  prior 23+2s handoffs, exclusive locks, one-shot DB-only reservation,
  owned rollback, and legacy/MD08 gates OFF are retained.
- A server/kernel stall, uncertain COMMIT or actual wall-clock work on the
  MiniPC is not proven by mocks. Independent root review and live timing
  evidence are still required before any production transition; admission HOLD.
