# MD08C5-F2-D2 — synthetic relay lifecycle under watchdog

Base 67794a2, main CI #479 SUCCESS. Integrates the lifecycle of two fixed,
synthetic Unix socket relay child processes into the existing scratch-only
supervisor. All operational launcher, KIS HTTPS, DB relay and DB role
activation gates remain unchanged. No production data, network or secrets.

## Contract

- Explicit synthetic_relays=True only, real host monotonic clock only.
  Same existing canonical registry lock and common launcher flock;
  durable pending is written before creating the private relay directory
  or spawning any child. Prior unresolved run blocks this mode too.
- Two direct Python children, fixed module and arguments, clean environment,
  no shell, separate sessions, Linux parent-death SIGKILL with expected
  parent PID checks before/after prctl. Only fixture threads, no descendant
  process, DNS/TCP/SQL or KIS traffic. Each uses the existing common AF_UNIX
  pump with one fixed synthetic exchange and bounded connection/bytes/idle.
  Child is not restarted, even if the exchange fails.
- Ready pipe plus directory/0600 socket identity, alive Popen handle and
  exact filename set. Record direct PID and socket inode evidence.
  Revalidate immediately before container start and after return.
  PID journal is evidence, never a kill-by-PID recovery mechanism.
- Additional exact bind mount of scratch relay directory to
  /run/md08-relays, read-only and rprivate. Existing network=none and
  five mounts remain. Verify resource/privilege settings including
  no-new-privileges, CPU quota, memory, PID cap, device/capability absence.
  No extra live credentials or arbitrary upstream target.
- Only explicit synthetic integration + harness permit and no live
  approval may run the PID1 probe. Fixed request/response on both Unix
  sockets, peer UID and path identity checked, no TLS or DB protocol.
  Probe before synthetic job setup; require probe marker plus existing
  synthetic worker outcome for watchdog PASS. Real worker still uses
  existing scratch SQLite and synthetic transport.
- Parent uses the existing launch deadline (cleanup reserve excluded)
  for child lifetime/readiness and container calls, existing overall
  deadline for teardown. PID1 probe has local cap 5s and host outer
  watchdog is unchanged. No additional run budget.
- Container cleanup then direct child TERM/wait/KILL/wait. Kill only
  unreaped children held by the parent; no PID/group sweep. Verify
  all children reaped and only positively identified sockets removed.
  Do not delete unknown/replaced files or sockets. If teardown is
  uncertain, preserve canonical pending. If no create ID exists after
  pending, preserve pending conservatively even if child cleanup verified.
- No background daemon/timer installation. No automated stale pending
  reconciliation. Registry and scratch evidence remain inspectable.

## Validation

Ten new pytest cases use real local child processes and Unix sockets with
the existing controlled Docker runner: normal exchange, absent probe
marker, unknown create, read-write mount drift, replaced socket preservation,
residual query failure, extra capability drift, fake clock rejection,
partial startup failure and killed ready child. Check pending before spawn
and create, exact PID reap, socket absence or foreign file preservation,
and no start on pre-start failure. No Docker daemon access in CI.

## Remaining work

D2 does not connect the actual KIS TLS or restricted PostgreSQL protocol to
the worker. Those individual integration tests remain separate evidence.
Actual Docker bind mounting/inspect metadata, PID namespace UID, host
clock sharing, parent crash and TERM-resistant process behavior, daemon
late start/create, external hard deadline and real container cleanup
require targeted host acceptance. Parent-death signal is not proof of
whole-host crash recovery, and filesystem or Popen stalls are not hard
bounded by this code. D3 must integrate admission/worker/approval window,
actual protocol boundaries and role/secret contracts without enabling live
traffic; F3 must prove the real MiniPC boundary and rollback readiness.
Production DDL, actual KIS/DB access, deployment and activation are excluded.
