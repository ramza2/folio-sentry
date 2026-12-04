# MD08C5-D2 — durable unresolved-run guard and deny-by-default network (offline)

Base: c23b4c1; post-merge CI #462 SUCCESS.

## Scope

- The D1 synthetic supervisor now uses a single private registry per host user:
  `~/.local/state/folio-sentry-md08-watchdog`. Explicitly provision this
  directory (0700, owned by the executing user, no symlink) only for approved
  MiniPC acceptance. No automatic provisioning or repair.
- Hold the registry flock from before scratch setup through final cleanup
  and evidence. The existing scratch progress flock remains nested inside it.
  Before Docker create, fsync a global pending intent with run ID, image ID,
  exact name, revision and scratch path. Retain the full returned container ID
  in a separate durable scratch record. Missing or malformed pending
  information is not evidence of absence.
- Any existing pending path blocks all subsequent calls to this supervisor,
  regardless of scratch parent or run ID. A nonzero or malformed Docker query
  never establishes absence. Check all oneshot-labeled containers before
  create, and after verified full-ID cleanup. Release pending only after
  successful cleanup and durable result, checking the pending inode identity.
  Keep the per-run intent and scratch evidence even on success.
- Anchor the monotonic execution budget before acquiring the registry flock
  and preparing scratch. Docker commands may use only remaining budget;
  preserve the cleanup reserve. This counts preparation against the budget
  but does not asynchronously interrupt a stalled filesystem operation.
- Deny every non-none network in both plan and argv builders. Require the
  exact KIS base endpoint (HTTPS, openapi.koreainvestment.com, port 9443);
  existing token/KR/US daily method/path allowlist remains. No bridge,
  outbound route, DNS changes, firewall changes, credentials or live requests.
  A fixed hostname at the application layer is not kernel egress isolation.

## Unresolved-run recovery (operator review only)

A blocked launch is not a permission to retry with a new run ID, delete the
registry, or remove a container by name. Preserve the pending record,
scratch intent, known full-ID record (if available), and result. Review
them with the expected revision and full image ID. Confirm the local Docker
daemon is reachable and query full IDs for the exact run and all oneshot
labels. If the create result is unknown, establish whether the original
daemon operation finished before considering cleanup. For a known ID,
validate name, full image ID and labels before any separately approved
cleanup. Failed queries, ambiguous identity, still-running requests, and
uncertain daemon recovery remain blocked. Do not remove pending on a
single empty query after an ambiguous create. No automated reconciliation
or pending-clear command is provided in this PR. Obtain explicit owner
approval with reviewed evidence for manual reconciliation. Preserve records.

## Remaining activation gates

The registry guard applies to this supervisor under the same user and
canonical registry. Other privileged callers, legacy C4 harnesses, or
manual Docker operations can bypass it; do not run those concurrently.
Daemon RPC timeout is not proof of cancellation. The real launcher still
cannot execute Docker, and real HTTPS is still blocked. Actual shared
monotonic clock/host admission integration, namespace/cgroup containment,
daemon recovery, and positive/negative MiniPC tests are required. C5-E
must prove the synthetic integrated path with network=none and no ops
changes. Before any live activation, separately establish an enforceable
KIS-only egress mechanism (TLS verification, DNS/address changes,
default-deny, no broad Docker bridge), approved DB access and validated
host deadline/watchdog integration. No live network allowance is asserted
or installed by D2. Keep existing MD06/backup behavior unchanged.

## Regression

Extend D1 fake-runner tests with 9 cases: unknown create and residual query
failure across different run IDs/parents, verified cleanup permits next
run, common registry lock, malformed pending, startup budget exhaustion,
network plan/argv denial, existing oneshot residue, missing registry.
Add 3 exact-endpoint rejection cases. Hosted CI required; real Docker and
host validation remain N/A until MiniPC acceptance. No merge, deployment,
KIS call, token issuance, timer or operating data change authorized.
