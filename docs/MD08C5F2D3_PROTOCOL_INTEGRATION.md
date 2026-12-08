# MD08C5-F2-D3 — isolated Collector protocol integration

Base 65f61e3, main CI #481 SUCCESS. Connects the existing collector/controller,
sealed synthetic permit, linked MD06 observations, HTTPS adapter, fixed
Unix TLS client and restricted PostgreSQL persistence in the dedicated CI
fixture. The production launcher, real relay and DB role gates stay blocked.
No production settings, credentials, DDL, deployment or external requests.

## Integration contract

- Host admission accepts an optional pre-existing monotonic outer deadline.
  It may shorten but never extend that deadline, and rejects invalid or
  exhausted budgets before systemctl reads. Existing default unchanged.
- Explicit CI-only opt-in restricted_ci_persistence on the collector and
  bundle. Requires GITHUB_ACTIONS, C2 isolated fixture and D3 protocol
  fixture flags, synthetic integration, false live constants and no live
  approval. No new runtime env switch activates this path. Existing CLI,
  MD05/MD06, API and default collector persistence are unchanged.
- The isolated transport wraps the real Md08KisHttpsAdapter with a
  KisUnixHTTPSConnection factory and fixture CA. Fixed hostname/SNI,
  one canonical RAW GET for the current approved key/window, exact dummy
  credentials/token and headers, no POST, alternate destinations, direct
  network fallback, retry or pagination. Validate window before debit.
- Actual DB URL guard checks isolated DB/user/port and the same absolute
  per-run Unix directory; query overrides rejected. Use restricted SQL
  function within existing commit transaction and progress lock. Recheck
  approved window before persistence and monotonic deadline before and
  after commit via existing pre-persist state validation. Empty window
  explicitly opens a restricted transaction. A commit followed by a
  deadline failure does not advance progress and needs reconciliation.
- Existing MD06 -> progress -> KIS locks, approval ID, request budget,
  durable HTTP intent, quality checks, conflict and commit/progress
  semantics retained. The DB function itself still does not independently
  enforce the exact approved date window; candidate collector does.

## CI evidence required

Expand existing isolated PostgreSQL test (no new workflow change needed).
Keep all C2 tests and fixture database/role cleanup. Use a third actual
restricted libpq connection through the DB relay, dedicated scratch
workspace, synthetic systemctl facts, same outer deadline for admission
and local protocol relay. Existing HostAdmission, bound snapshot provider,
real controller and sealed synthetic permit drive exactly one KR window.
Seed dummy cached token in scratch only. Local TLS endpoint is loopback,
with ephemeral hostname-matching certificate; substitute KIS and DB relay
gate/dial/resolve only in fixture. Existing actual relay pumps transport bytes.
Prove canonical HTTP query/SNI, one GET and no POST, durable request debit
and INTENT_RECORDED visible before response, then REQUEST_ATTEMPTED with
same attempt/window immediately before actual persistence, real DB committed RAW/KIS/
PARTIAL/nonfinal row, KR progress advanced once and US unchanged.
CI marker FOLIOSENTRY_MD08F2D3_COLLECTOR_TLS_DB_PROGRESS_PASS required.

24 added unit cases: 5 host deadline cases, 19 protocol guards (fixture flags,
invalid window, forbidden request, one attempt, expired deadline, mismatched
window, wrong DB socket/query). Existing backend and auth-db-migration tests
must pass. No local or CI success claimed before results.

## Remaining production integration

This is in-process CI protocol acceptance, not real Docker/PID1 worker
protocol integration. Synthetic D2 children still perform fixed byte probes,
not TLS or PostgreSQL forwarding. The host admission common lock is held for
the admission test only, not a new complete production supervisor. Real
launcher must own registry/common launcher locks throughout, bind actual
admission/worker deadlines and approved run/window, provision reviewed DB
role and private secret mount, supervise actual fixed relay children and
verify no direct fallback. Actual MiniPC network=none mount/UID, pinned DB
endpoint, real host timing and process/container/socket cleanup still
unverified. No production flag flip, role creation or deployment without
separate review/approval. C2 direct SQL date scope and effective cluster
PUBLIC privilege constraints must be addressed before live activation.

## CI #482 correction

Backend 1088 passed; C2 restricted SQL/replay marker passed. New D3 test
failed with masked KIS_SHARED_QUOTE_REQUEST_FAILED. Source review found an
incorrect fixture assertion: record_http_intent persists INTENT_RECORDED
before HTTP, while mark_http_request_attempted transitions on return or
failure. Assert the exact job/attempt/window and durable debit before
response, observe REQUEST_ATTEMPTED immediately before calling the original
restricted persistence, and require cleared intent after progress advance.
Fixed stage-only diagnostic on failure; no raw payload/secret logging.
No controller/transport/runtime safety gates changed in this correction.
Full root-cause confirmation requires CI rerun success.
