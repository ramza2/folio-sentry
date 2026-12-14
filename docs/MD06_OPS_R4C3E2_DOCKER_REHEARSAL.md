# MD06-OPS-R4C3-E2 — disposable Docker release rehearsal

Base 9f290a4c (PR #86, main CI #503 SUCCESS). This test is not a deployment
script. It is restricted to the GitHub-hosted ramza2/folio-sentry runner,
local default Docker socket, unique run/attempt Compose project, non-root
runner and empty project resources. A random disposable database marker is
required by every fixture DML entrypoint. No operating services, credentials,
data, host paths, external networks or KIS requests are used.

## Rehearsal contract

- Build actual production Backend and Frontend Dockerfiles. Compose overlays
  production + MD05 + conflict + MD07 + SIG01/02/03; CI-only override uses
  internal private network (DB/backend/frontend only) and separate test HTTPS
  edge with self-signed certificate and loopback-only 18443. No public
  certificate/Traefik/DuckDNS/production domain. No DB/API port published.
  All manual provider flags off, dummy credentials, shared KIS state empty.
- Seed four fictional instruments in legacy quality02 using the existing
  strict reference repository, bootstrap synthetic owner, compare table
  counts + complete sorted row fingerprints before/after conflict01.
- Real collection admission: actual runtime UID and 0400 read-only bind
  mount, DB URL/session/revision/trigger checks, positive and negative
  collection preflight, real collector storage and durable same-day guard
  with synthetic provider. No production CI-bypass flags in container.
- Start real PID1 single-worker API and production Nginx. Real HTTPS
  Chromium (test-only self-signed certificate trust override), secure cookie,
  WebCrypto, owner UI, conflict comparison, read-only UI hold and actual
  denied mutation. Switch independent manifest scope on disposable host
  inode: collection false, resolution true. Desktop chart navigation and
  explicit two-step correction; check chart reload, three analysis endpoints
  unblocked, replay denied; mobile viewport 390x844, existing-value decision
  and immutable audit display. No mocked API responses.
- Issue one synthetic approval, restart only candidate API, old approval
  rejected with preserved owner session, fresh review succeeds. Actual
  300-second expiration and cross-session coverage are reused from R4C3-B
  disposable PostgreSQL CI; do not sleep five minutes merely to repeat.
- Evidence-vs-correction race: actual evidence transaction holds price row,
  actual HTTP resolve from second process waits (observed pg_stat_activity),
  evidence commits, correction rejected, old close and evidence preserved.
  Test evidence-first ordering; reverse ordering not separately rehearsed.
- MD08 live execution remains blocked. Verify final four conflicts/three
  resolutions plus one pending evidence-protected bar, non-final PARTIAL
  values. Check synthetic KIS state remains empty.
- Quiesce only test app, pg_dump custom archive, restore into separate
  folio_restore DB inside disposable PostgreSQL instance (never overwrite
  source), compare full sorted row fingerprints for owner/session,
  instrument/tracked, bars, evidence, conflict and resolution, revision;
  restored audit mutation denied by trigger. Existing Backup E2E covers
  standard backup scripts; no production backup or restore performed.
- EXIT trap removes only unique project containers/networks/volumes/local
  images and private temp directory; validates absence. No global prune.
  Browser state and dump are synthetic but never uploaded. Runner owns
  build cache; it is discarded by hosted runner teardown. Cleanup failure
  must fail job. If runner is abruptly terminated, hosted VM disposal is
  residual cleanup boundary.

## CI execution and approval

New standalone workflow `MD06 R4C3-E2 Docker Rehearsal` runs on relevant PR
changes or manual dispatch; no automatic duplicate run on main. Existing
standard CI runs as usual. Both results must be independently verified,
including actual static markers, before squash approval. A green standard
CI alone does not prove E2.

Required markers (actual evidence, not expectations):
- FOLIOSENTRY_MD06_R4C3E2_ISOLATION_CONFIG_PASS
- FOLIOSENTRY_MD06_R4C3E2_LEGACY_SEED_PASS
- FOLIOSENTRY_MD06_R4C3E2_MIGRATION_PRESERVATION_PASS
- FOLIOSENTRY_MD06_RELEASE_COLLECTION_READONLY_PREFLIGHT_PASS
- FOLIOSENTRY_MD06_R4C3E2_REAL_ADMITTED_COLLECTION_PASS
- FOLIOSENTRY_MD06_R4C3E2_REAL_MOUNT_AND_WORKER_PASS
- FOLIOSENTRY_MD06_R4C3E2_BROWSER_READ_ONLY_HOLD_PASS
- FOLIOSENTRY_MD06_R4C3E2_DESKTOP_CORRECTION_PASS
- FOLIOSENTRY_MD06_R4C3E2_MOBILE_KEEP_PASS
- FOLIOSENTRY_MD06_R4C3E2_RESTART_REPLAY_PASS
- FOLIOSENTRY_MD06_R4C3E2_EVIDENCE_CORRECTION_LOCK_PASS
- FOLIOSENTRY_MD06_R4C3E2_FINAL_DB_PASS
- FOLIOSENTRY_MD06_R4C3E2_NO_KIS_STATE_WRITES_PASS
- FOLIOSENTRY_MD06_R4C3E2_BACKUP_RESTORE_PASS
- FOLIOSENTRY_MD06_R4C3E2_REHEARSAL_PASS
- FOLIOSENTRY_MD06_R4C3E2_CLEANUP_PASS

No operating approval manifest is generated, no production deployment,
migration or correction. Actual host systemd timers, scheduler image pin
and external TLS routing remain R4D read-only preflight; no hosted runner
can claim MiniPC systemd or actual KIS verification. Existing unit tests
cover scheduler receipt/MD08 observation compatibility, existing backup
CI covers backup scripts. Release candidate runtime behavior is tested
here without real KIS. Existing E1 and R4C3-C browser-independent checks
remain applicable. R4D requires separate owner approval.

## Rehearsal #1 startup correction

Standard CI #504 passed; rehearsal #1 (48509563242) reached legacy seed,
migration preservation, real admission/collection and healthy backend/frontend.
Edge exited 1 after starting before frontend. Exact Nginx error was not retained;
upstream DNS startup ordering is the leading hypothesis, not a confirmed cause.
Require frontend health dependency and staged startup, then run nginx -t on the
same isolated mounts/networks before edge start. Require the additional marker
`FOLIOSENTRY_MD06_R4C3E2_EDGE_CONFIG_PASS`. On failure, classify bounded synthetic
edge diagnostics without printing raw logs. Browser HTTP checks accept repeated
no-store directives (API plus production proxy) only; no caching policy relaxed.
The failed run cleanup passed. No application changes or production actions.

## Rehearsal #4 readiness correction

Standard CI #507 passed all eight jobs. Rehearsal #4 (48510602533)
passed migration, admission/collection, frontend readiness and nginx -t.
Edge started, but Compose --wait failed with `has no healthcheck configured`.
The edge intentionally disables the inherited HTTP healthcheck. Start only
edge without --wait after verified healthy dependencies; require exact running
container ID plus bounded host HTTPS requests (certificate verification enabled)
to both frontend root and API readiness. Additional required marker:
`FOLIOSENTRY_MD06_R4C3E2_EDGE_HTTPS_READY_PASS`. This changes only rehearsal
orchestration, not the application's readiness policy or live admission.
Cleanup passed on the failed run; browser and subsequent checks were not reached.

## Rehearsal #6 browser diagnosis and accessible controls

Standard CI #509 passed all eight jobs. Rehearsal #6 (48512291661)
passed HTTPS readiness and real manifest/PID1 verification. It reached
Owner login and portfolio navigation, then timed out on the exact implicit
label "종목" in the conflict panel. The log does not distinguish missing
panel data from ambiguous label text (nested select options). Explicit
accessible names for filters, evidence and chart date, and a named audit
group remove this ambiguity. Browser uses named comboboxes and validates
real capability/summary/page responses using the existing exact production
parser before interaction. On failure report only allowlisted UI structural
counts, static flags and endpoint categories/status codes. No security guard,
price contract or actual browser interaction has been bypassed. The failed
run cleanup passed. Desktop correction, mobile, restart, race and restore
remain unverified. No MiniPC or operating data changes.
