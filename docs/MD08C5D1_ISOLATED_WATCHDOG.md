# MD08C5-D1 — isolated Docker watchdog (offline)

Base: 406ff85, post-merge CI #460 SUCCESS.

## Scope

The new synthetic-only supervisor accepts an already-built local image
ID and verifies its exact revision, run labels, policy and entrypoint.
It creates a fresh private scratch workspace with synthetic credentials
and scratch SQLite using the existing harness. It never uses production
DB/credential mounts. The Docker client is restricted to the local Unix
socket on the host; the socket is not mounted. Network mode must be none.
Both real launcher and live HTTPS code blocks remain unchanged.

The host validates lexical mount paths without hiding symlinks through
resolve(), checks leaf inode identities before create/start, and checks
Docker-inspected bind source/destination/RW policy before start.
Existing launcher locks are checked as private regular files with one
link and stable inode identity before truncation; no repair/chmod of
an unsafe lock. The new supervisor owns its scratch launcher flock
through final cleanup/evidence.

## Lifecycle

- Persist a unique per-run intent in the private parent before create;
  fsync file and directory. Retain it even after success.
- Use docker create (no image pull, no auto-remove) and capture the
  complete container ID. Inspect exact name, image and all plan labels
  and expected network, user, mount and isolation policy.
- Recheck the linked snapshot and mount identities before docker start -a.
- Bound CLI calls by the remaining monotonic budget. Reserve 30 seconds
  for cleanup. No operation extends the deadline. Normal exit must
  agree with inspected container state and synthetic outcome.
- On timeout/failure, re-inspect the known full ID, remove only that
  verified container (force if still running), and require successful
  full-ID and run-label residual queries. Never infer absence from a
  failed query. No image deletion/prune.
- If create times out without a known full ID, leave the intent and
  scratch evidence for manual reconciliation. Never delete by name
  or guess an ID. Reusing that run ID in the same parent is blocked.
- Persist result without raw credentials or raw Docker output; retain
  workspace and image for later evidence review. Cleanup_verified means
  the known container was removed and residual queries succeeded.

## CI vs real proof

Nine regression cases cover normal lifecycle, client timeout, identity
mismatch, wrong network, mount replacement, failed residual query,
uncertain create/re-entry, ancestor symlink and hardlinked lock.
CI uses an injected Docker runner, not a real daemon.

A bounded Docker CLI timeout is NOT proof that the daemon cancelled
its request. A daemon outage, exhausted cleanup budget, host SIGKILL
or loss of the returned ID requires manual reconciliation; the
durable intent is deliberately retained. No claim of global blocking
across different scratch parents/run IDs, or of kernel-level cgroup
cleanup. Path revalidation reduces but does not eliminate privileged
concurrent mount replacement. New supervisor is a separate scratch
entrypoint for C5-E, not the previous C4 synthetic harness or real
launcher replacement. Its runtime budget starts after scratch fixture
preparation. Real host-admission deadline integration, egress
allowlisting (network=none here is not live KIS egress proof), durable
global unresolved-run guard, daemon-side lifecycle/cleanup, and
actual MiniPC tests remain C5-D2/E. No live activation, token issuance,
operating environment change, merge or deploy authorized by this PR.
