# MD08C5-F2-D1 — Watchdog execution boundary hardening (offline)

Base d0bd3ad, main CI #477 SUCCESS. First integration step for F2-D.
This PR hardens the existing scratch-only watchdog before adding supervised
relay children, mount changes and a real worker connection contract. Existing
live gates, MD06/backup policy, registry lock order and no-network rule remain.
No operating DB/credential access, actual Docker calls in CI or deployment.

## Deadline and identity

- One existing monotonic run deadline and cleanup reserve, no extension.
  For each Docker command use the earlier of its command cap and phase
  deadline; validate the clock and timeout before invoking the runner and
  validate the deadline again after successful/failed return.
- Reject invalid, nonfinite or regressing monotonic observations. If the
  clock is untrustworthy do not execute additional Docker operations; preserve
  unresolved registry evidence.
- A successful late create may return an exact full container ID. Record it
  durably for identity-checked cleanup only; do not continue to start. Unknown
  ID or uncertain creation remains pending. Never clean by name or prefix.
- Inspect config/labels/host/state/restart/mount structures explicitly rather
  than treating malformed nested values as valid or throwing AttributeError.
  Require actual bool mount RW and actual int exit code.
- Reinspect exact container identity, existing policy and created state
  immediately before start; revalidate mount fingerprint, fixture secrets
  and linked snapshot after that inspection. Repeat identity/policy and typed
  exited-state checks after start returns before success is possible.
- Cleanup is still exact-ID identity checked. A failed/late cleanup command
  or residual query, unknown identity or clock/deadline uncertainty leaves
  pending. Require time remaining after evidence write before clearing it.
  A scratch result can exist even when pending remains (e.g. late fsync);
  canonical registry pending has precedence. No automated reconciliation.
- A synchronous command timeout is not proof of daemon-side cancellation.
  Actual late daemon create/start, OS/filesystem hangs and host crash remain
  unproven; the added post-return checks are not an independent hard watchdog.

## Lock contract

The host common launcher flock uses md08c4b-launcher.lock. The worker's
MD06/progress/KIS locks are separate. Future integrated host code must
take registry -> common launcher lock, not hold the worker's progress
transaction lock while waiting for the worker. Keep existing worker order.
Do not install another daemon or start multiple launchers.

## CI

24 new focused regression cases in existing watchdog suite:
late image/create/start/rm/residual-query success; malformed inspect and
labels; drift at final prestart inspect and after start; typed exit code;
invalid monotonic clock; malformed command result; late evidence write;
snapshot invalidation during final inspect. Docker runner is a controlled
fixture, not an actual daemon; earlier E1/E2 MiniPC evidence applies to the
previous implementation and targeted new host checks are required.

## F2-D remaining integration

D2: supervised per-run relay child processes, readiness/socket identity
and bounded TERM/KILL/reap, registry pending before any child spawn,
teardown proof for all children, strict relay-only RO mount/worker path
and full inspect/resource policy. D3: bind actual host admission deadline,
TLS adapter and restricted PostgreSQL connection/commit contract to existing
supervisor, enforce approval/job/window (including date bounds), preserve
MD06 lock/rate-limit/no-retry/intent, offline integrated end-to-end acceptance.
F3: targeted MiniPC containment/daemon/host deadline/cleanup proof, read-only
effective DB ACL preflight and approved activation plan. No live flag change
or production DDL in D1. This PR does not integrate the relay or activate
collection; those tasks remain mandatory before live use.
