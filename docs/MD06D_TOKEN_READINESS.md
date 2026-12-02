# MD06D — Auto-collection token readiness (Option A)

## Boundary
- Read-only shared-state readiness inspection before MD06 durable attempt markers.
- When only the rolling 24h token issue gap blocks, allow **one** unlocked sleep bounded by the market-local 06:00–12:00 window and `MAX_DEFER_SECONDS=600`.
- Re-check readiness under the collector lock immediately before marker creation; `call_quote` still re-validates under the KIS flock before any OAuth POST.
- Auth/HTTP/network/DB/cap/flag/state errors are **not** deferrable.
- Does **not** shorten `MIN_TOKEN_ISSUE_GAP`, raise auto/manual caps, delete markers, retry after marker, issue live KIS tokens in CI, migrate DB, or change timers by merge alone.

## Ordering
```
window → targets/schema → token readiness
  → (optional single unlocked defer + re-check)
  → collector lock → readiness re-check → reserve marker
  → provider I/O → store
```

## Statuses (counts only; no secrets)
| Status | Marker | Meaning |
|--------|--------|---------|
| `TOKEN_NOT_READY_GAP` | no | Gap still active after policy bound |
| `TOKEN_NOT_READY_DENIED` | no | Flag/cap/state/window change |
| `STOPPED_ON_ERROR` | yes | Post-marker failure; no auto retry |

## Ops notes
- 2026-12-01 KR/US first auto collection PASS; SIG01 populated chart PASS.
- 2026-12-02 KR failed with marker reserved under pre-MD06D marker-before-issueability ordering (`TOKEN_EXPIRED_BLOCKED_BY_24H_ISSUE_GAP` diagnosis). Existing 12-02 marker must **not** be deleted by this change.
- systemd `TimeoutStartSec=20min` must remain strictly above `MAX_DEFER_SECONDS` plus worst-case 15-target pacing.
- Merge/deploy/pin update and timer reactivation remain separate approvals.
