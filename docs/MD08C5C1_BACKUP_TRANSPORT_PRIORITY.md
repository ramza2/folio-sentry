# MD08C5-C1 — backup and transport-boundary priority (offline)

Base: main f43b6d1 (MD08C5-B), post-merge CI #456 SUCCESS.

## Scope and behavior

- The stdlib host observation writer publishes explicit backup facts in
  the existing observation JSON: timer/service state, next fire, time,
  clarity, imminent status. They are covered by the linked snapshot digest.
  Legacy observation writers can omit the field for existing single-root
  tests, but linked collector admission/provider requires it.
- Recompute the five-minute backup guard at read time, not merely trust
  an earlier imminent boolean. Missing, malformed, stale, unknown,
  executing or imminent/overdue backup facts fail closed.
- Reject incomplete enabled MD06 timer observations at admission.
- Linked provider rechecks backup and observation freshness at return,
  including time elapsed during target-count evaluation. Continue to
  reject generation drift rather than adopt another snapshot.
- The existing MD06 -> progress -> KIS lock order is unchanged.
  The final MD08-only schedule check runs in the owning thread, after
  durable quota reservation and immediately before entering the transport
  wrapper's inner callable. It checks both market windows, service/lock,
  headroom and wall/monotonic slice deadlines. Recheck the transport
  deadline after the guard. No changes to MD05/MD06 or shared ledger code.
- When a request is blocked after debit, retain the reserved quota,
  token attempt marker (where applicable), and durable intent. Existing
  transport error handling may report KIS_SHARED_TOKEN_REQUEST_FAILED or
  KIS_SHARED_QUOTE_REQUEST_FAILED; these are not evidence of network I/O.
  No automatic retry, refund, or coverage advance. Existing recovery
  procedures remain required.

## Tests

Synthetic linked writer fixtures: backup field emitted; missing, unknown,
running, malformed, expired, overdue and enabled-without-next-fire facts
block admission; backup guard crosses horizon during evaluation.
Synthetic KIS transport: priority changes after durable POST or GET debit;
the affected transport call is never entered, intent and debits remain.

## Remaining gates (C5-C2, C5-D/E/F)

This is a last check of fresh *observed* facts, not direct systemctl
access from the worker, nor a transactional barrier across scheduler
changes and network I/O. No user bus or Docker socket mounts added.
Manual starts immediately after a published observation may be unknown.
Host launch must obtain immediate authoritative facts and establish a
safe admission/deadline contract; refresh overlap can still conservatively
stop a run. Do not suppress or freeze the publisher to improve throughput.
Full startup/teardown budget, prelaunch host backup coordination, actual
namespace containment, mount/egress identity and integrated MiniPC
synthetic checks remain required. Actual KIS HTTPS and ops launcher stay
hard-blocked. No systemd installation, migration, merge or deployment
authorized by this patch.
