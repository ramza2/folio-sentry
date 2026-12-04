# MD08C5-C2 — host admission and bounded worker budget (offline)

Base: bef8d30, post-merge CI #458 SUCCESS.

## Host admission

The real-systemctl, read-only launcher path now obtains KR/US collection
timer and service state plus backup timer and service state inside the
existing common launcher flock, after mount/plan validation. It compares
all six unit reads to the linked snapshot rather than relying on a backup
observation taken before acquiring that lock.

The real host path requires enabled, active timers, idle services, known
future timer fires, and agreement with the linked snapshot. Reject a
changed/missing generation, unknown host status, open market-local
collection window, insufficient 120-second MD06 headroom (including the
06:00 window before the 07:00 timer), or backup within five minutes.
Admission uses a 12-second elapsed-time ceiling, two-second clock-delta
tolerance, and ten-second minimum observation freshness headroom.

No systemd enable/start/stop, publisher pause, forced refresh, or scheduler
changes. If refresh overlaps admission, reject and require a new owner
invocation. Do not automatically retry a durable collection attempt.

## Whole-run budget contract

An admitted host plan includes an absolute monotonic deadline anchored
at the beginning of admission. PID1 checks that deadline and deducts
startup work before passing a reduced timeout to the isolated worker.
Reserve 30 seconds for TERM/KILL and exit/cleanup. Reject nonfinite,
nonpositive, expired or oversized budgets. Synthetic runs use a local
monotonic budget, never a supplied host deadline.

The host launcher remains code-blocked. Printed argv is diagnostic,
not permission to launch a collector. The backup-fixture path remains
offline/test-only. No live HTTPS, new token issuance, or ops DB writes.

This is a deadline/admission contract, not a hard outer host watchdog.
It cannot interrupt a stalled systemctl sequence or Docker operation
at the admission ceiling; each systemctl query is independently bounded
and the elapsed ceiling is checked after the reads. Host-wide enforcement,
Docker start/stop/remove and namespace/cgroup proof, shared monotonic
clock identity, and retention of the common flock through cleanup must
be implemented/verified before activation (C5-D/E). The Python PID1
budget starts in main; import/startup before main on the real path is
accounted for by the earlier host deadline.

Fresh observed facts are not atomic with systemd state changes. C5-C1
continues to enforce the same digest and freshness at transport boundaries.
Manual host service starts immediately after observation remain a residual
race; no claim of transactional scheduler/network exclusion. Actual
integrated MiniPC verification remains C5-E.

## Validation

Deterministic scratch snapshots and injected systemctl reads test matching
six units, KR/US/backup service changes, changed backup timer, query
failure, concurrent link invalidation, elapsed/clock-jump denial, stale
startup headroom, approaching market window, invalid budgets and exhausted
worker time. Hosted CI required. No production change, merge or deployment
authorized by this PR.
