# MD08C5-F3B2 — end-to-end PostgreSQL TLS/HBA candidate

Base: 3533a8319a02489d3a1a9c94aae37b6be72fd0f9 (PR #91).
Status: candidate, live HOLD. No production DB/HBA/configuration change.

## Selected design

libpq on a Unix socket cannot negotiate PostgreSQL TLS. Instead use a
single ephemeral worker-local IPv4 loopback listener, a fixed private Unix
socket and the existing raw TCP DB relay. Both bridges transport opaque
bytes; libpq negotiates PostgreSQL TLS with the actual database, not with
the relay. The CI candidate uses fixed certificate DNS identity
md08-db-ci.invalid and numeric hostaddr=127.0.0.1 (no DNS lookup),
sslmode=verify-full, explicit private CA file, channel_binding=require,
gssencmode=disable, sslnegotiation=postgres, one physical connection,
no retry or generic URL/PG* override. PG session identity and pg_stat_ssl
must confirm expected DB, user and TLS version before yielding.
Existing F2D4 worker and all live activation gates stay unchanged.
The new raw connection is not wired into the collector or launcher.

## Disposable CI fixture

A second PG17 Docker container on the hosted runner, unique name/label,
random loopback port, only loopback IPv4/IPv6 listen, ephemeral CA/server key
and synthetic SCRAM credentials. No edit to the existing CI service.
The test HBA admits writer + exact DB + IPv4 /32 + hostssl SCRAM; denies
other hosts/DBs/roles, plaintext, local writer, IPv6 and physical replication.
Local postgres trust exists solely for fixture provisioning, not a proposed
production admin rule. A synthetic decoy role and second DB really exist.
Actual libpq worker bridge -> Unix relay -> PG17 positive connection and
pg_stat_ssl check. Direct negative tests verify rejection class; relay
alternate source, wrong trusted CA and password exercise worker failure.
The test observes one connection call and one relay dial, second relay
attempt rejection and cleanup. Actual production Docker endpoint pin is
not tested: fixed relay gate and dial substituted only in fixture.
Container and anonymous volume removed by unique ownership check; temporary
certificates, secrets and sockets removed. No logs of raw credentials.
Offline tests check gates, CA file identity and libpq overrides.

Markers (only upon actual successful hosted CI):
- FOLIOSENTRY_MD08F3B2_E2E_TLS_SCRAM_PASS
- FOLIOSENTRY_MD08F3B2_HBA_DENIAL_PASS
- FOLIOSENTRY_MD08F3B2_CERT_AND_NO_FALLBACK_PASS
- FOLIOSENTRY_MD08F3B2_ISOLATED_TLS_HBA_PASS

## Remaining gates / limitations

Fixture host networking is not the real worker's exclusive network=none
namespace. A local namespace peer could consume the single bridge attempt;
real namespace, peer/mount identity, trusted CA installation/rotation,
supervisor deadline, hard kill/crash and remaining session cleanup must
be validated separately. A successful scope and TLS check is not authority
to activate MD08 or install HBA. CI HBA is intentionally restrictive on a
disposable instance; actual first-match rule ordering and current services,
source IP, cert, role and effective ACL are F3B3 inventory inputs. F3C
requires separately approved install/revoke/rollback plan. No new
production credentials, no KIS calls, no migrations/deployment. Existing
MD06 tests remain selected by CI impact gate. Hosted CI not run at authoring.

## R1/R2 CI correction history

- CI #522: fixture startup timeout; R1 passes the generated admin password
  environment to Docker, retains the stopped fixture until fixed-category
  diagnostics are recorded, and removes only that container and its volume.
- CI #523: PostgreSQL startup, worker TLS session establishment and SQL
  identity query reached; normal bridge exit failed with
  MD08_F3B2_BRIDGE_FAILED. Exact socket errno was not retained.
- R2 candidate: preserve a duplicate of the existing TCP descriptor while
  libpq closes, then bounded half-close and terminal drain until EOF
  (64 KiB maximum, 2s per read and existing absolute deadline). This avoids
  a premature TCP close with late TLS terminal bytes; it is not a second
  connection or acceptance of application data. Non-EOF, over-limit and
  other socket errors fail closed. Bridge errors report fixed codes or
  numeric errno only. Real loopback socket regressions cover empty, late,
  limit and excessive terminal bytes. Local isolated helper reproduction
  passed; full PostgreSQL/relay CI still required. No existing failed CI
  evidence is replaced, and no HBA/TLS security check is relaxed.

## R3 — chained relay terminal handling

- CI #526: worker TLS connection and R2 worker bridge close returned;
  FixedPostgresRelay completion assertion failed. The previous fixture
  discarded its precise exception. Do not claim a confirmed root cause.
- Actual Linux loopback reproduction: repeated SHUT_WR after a completed
  bidirectional FIN exchange returns ENOTCONN (107), SO_ERROR=0 and EOF.
  RST instead produces a pending socket error. This is an observed kernel
  case, not proof that CI #526 encountered the same errno.
- Shared bounded pump now recognizes only terminal IPv4 ENOTCONN with
  both buffers empty, no pending SO_ERROR and nonblocking peek EOF, after
  opposite-direction EOF. Any other error or pending data remains failure.
  No relaxation of byte/idle/deadline/peer/connection limits. Stream faults
  retain their original fixed public code plus sanitized stage/errno.
- CI fixture records the actual FixedPostgresRelay error and checks zero
  writer sessions after successful and denied rounds. A bounded read-only
  census permits backend teardown scheduling; no writer reconnect or
  forced termination.
- Added actual TCP FIN and RST regression tests and chained TCP-Unix-TCP
  duplex/late-terminal-byte test. Local extracted-function harness passed
  13 cases (10 chained repetitions, 2 FIN guard cases, 1 RST case).
  This is not a run of the complete repository suite or PostgreSQL TLS.
  Full hosted CI and the HBA rejection matrix remain mandatory.
- Prior CI #522/#523/#526 failure evidence retained. No deployment,
  production DB/HBA change, KIS call or live activation.


## R4 — isolate actual reset; retain fail-closed acceptance

- CI #531 at e7b143110de26fe6dea754c5f1e2fec2d8afb0ad failed with
  MD08_F2A_STREAM_FAILED, recv, errno 104 (ECONNRESET). The R3 ENOTCONN
  hypothesis is not the reported error. No reset-to-EOF conversion.
- PostgreSQL protocol specifies frontend Terminate followed by closing the
  connection (https://www.postgresql.org/docs/17/protocol-flow.html).
  A historical report of TLS close-related TCP RST exists
  (https://www.postgresql.org/message-id/20190427105513.nqwaetx23t4j4kj6%40hjp.at).
  Neither establishes the cause of the current PG17 fixture failure.
- Capture only side, stage, errno, EOF/FIN flags, pending/count bytes and
  whether verified SQL rollback completed before close was initiated.
  Observe frontend Terminate via a temporary libpq trace enabled only after
  successful auth/query/rollback; emit only the boolean, not trace contents.
  Correlate the exact backend PID with the disposable server disconnection
  log, and assert zero writer sessions. Server disconnection is not proof
  of clean transport or transaction success.
- Compare direct libpq TLS termination using the same disposable PG
  instance and close helper. This is a separate read-only control, not a
  worker retry, fallback, or production route. Continue HBA/certificate
  checks after a positive connection's relay-only terminal failure if all
  earlier identity and cleanup assertions passed. The final strict gate
  still fails for any abnormal positive relay outcome. No overall PASS
  marker is emitted on HOLD. Other assertion failures remain hard failures.
- Added actual loopback RST regression for the new metadata and unchanged
  failure verdict. Full repository/PG17 validation awaits hosted CI.
- Production code activation, HBA, DB, KIS, credential and deployment
  boundaries remain unchanged. R4 is a diagnostic revision, not a claim
  of corrected terminal transport or permission to merge an unsuccessful CI.


## R5 — replication matcher and direct-close isolation

- CI #537 at 528d1430b5a807f356a5700c37a0b26037c14593: supplied
  failing-step log confirms Terminate traced, exact backend disconnection,
  verified TLS/SQL, zero writer sessions, upstream recv ECONNRESET(104)
  after close began, client EOF/FIN true, pending buffers (0,0).
  The independent direct TLS close control also returned OSERROR_104.
  This establishes that the reset can occur without either relay, not
  that all resets are harmless or that the TLS shutdown was graceful.
- Actual replication admission was denied by HBA. Its specific message
  is "pg_hba.conf rejects replication connection", not the ordinary
  connection denial substring. Match that exact rejection class.
  Ordinary HBA/cert/password and strict relay acceptance remain intact.
- Add an independent read-only direct TLS control with a duplicated TCP
  descriptor but no explicit post-PQfinish SHUT_WR. Observe bounded
  EOF/reset/timeout, then assert zero writer sessions. This distinguishes
  the existing R2 half-close helper from natural PostgreSQL peer closure.
  It is not a worker fallback, retry or production connection.
- The strict transport gate remains FAIL for the known upstream reset.
  A possible future acceptance contract could distinguish application
  completion and confirmed terminal peer reset from clean transport EOF,
  but requires explicit approval and separately tested supervisor evidence;
  neither blanket ECONNRESET suppression nor PASS reclassification is
  implemented here. Full CI remains unverified. No operating changes.


## R6 — explicitly approved isolated-CI termination contract

User approved separating authenticated SQL completion from transport
termination only in the disposable CI fixture, after reviewing R5 evidence.
CI #539 at 21f35badcc12ce9ff74e28dfffcbcc1875619d60 supplied:
Terminate traced once, exact server disconnect, zero writer sessions, upstream
recv ECONNRESET after close started, client EOF and FIN, both pending buffers
zero, direct close with and without extra FIN both ECONNRESET, HBA denial
PASS and cert/no-fallback PASS. The R5 strict EOF gate still failed.
All earlier failure evidence stays historical; no CI rerun is reported as
a retroactive success.

The new pure classifier under backend/scripts is not an app module and is
not used in production worker, relay, collector or launcher. Its states are:
- CLEAN_EOF: exactly one clean relay result and zero relay errors plus
  successful SQL, Terminate, exact backend disconnect and cleanup evidence.
- VERIFIED_TERMINAL_RESET: exactly one raw MD08_F2A_STREAM_FAILED error
  with recv/upstream/ECONNRESET after verified SQL rollback and close start;
  client EOF and propagated FIN true, upstream EOF/FIN false; both buffers
  empty, positive bounded byte counts, zero clean relay results. Both
  independent direct controls must reproduce errno ECONNRESET. In addition,
  the exact backend disconnect must be observed, zero writer sessions,
  completed worker close, stopped relay thread, owned socket and directory
  removed, within deadline, fixed TLS connection policy, one physical
  connect call and dial, second relay attempt denied. Missing or malformed
  evidence is not admissible.
- STREAM_FAILED: wrong phase/direction/errno, early reset, pending data or
  inconsistent raw failure.
- CLEANUP_FAILED: explicit failed cleanup or remaining writer sessions.
- UNVERIFIED_TERMINATION: missing or contradictory observations.

The raw relay error remains a failure and poisons the relay. A verified
terminal reset is NOT clean TCP EOF, proof of graceful TLS close_notify,
or proof of a committed transaction. This fixture verifies read-only SQL,
identity and rollback. It is not an operational execution receipt. The
strict negative matrix, direct controls, CA/SCRAM/hostname and connection
limits, and container/volume cleanup stay mandatory. Any other failure
remains CI FAIL. The old E2E_TLS_SCRAM_PASS marker remains clean-EOF-only;
a reset emits FOLIOSENTRY_MD08F3B2_VERIFIED_TERMINAL_RESET instead, plus
CI_ADMISSION_ONLY=YES. The aggregate CI contract PASS marker and the
existing isolated TLS/HBA PASS marker are emitted only after the admitted
classification, all negative cases and fixture cleanup complete.
Offline tests reject missing fields, malformed values, wrong directions,
early resets, pending data, conflicting clean results, missing controls,
cleanup failures and retries. No actual KIS, Cursor, production DB/HBA,
deployment, activation or approval to merge follows from this contract.
