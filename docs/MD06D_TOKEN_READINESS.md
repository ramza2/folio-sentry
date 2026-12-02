# MD06D — Auto-collection token readiness (Option A)

## Boundary
- Read-only shared-state readiness inspection before MD06 durable attempt markers.
- Usable cached tokens still require **≥1** remaining rolling-24h request slot; new issue keeps the **≥2**-slot check. Cap shortfall → `TOKEN_ISSUE_DENIED` / host `TOKEN_NOT_READY_DENIED` (no marker).
- When only the rolling 24h token issue gap blocks, allow **one** unlocked sleep bounded by the market-local 06:00–12:00 window and `MAX_DEFER_SECONDS=600`.
- Under the collector lock, re-check **collection_window** (including exact local noon) and readiness immediately before marker creation.
- `call_quote` still re-validates under the KIS flock before any OAuth POST or quote GET (fail-closed).
- Auth/HTTP/network/DB/cap/flag/state errors are **not** deferrable.
- Does **not** shorten `MIN_TOKEN_ISSUE_GAP`, raise auto/manual caps, delete markers, retry after marker, issue live KIS tokens in CI, migrate DB, or change timers by merge alone.

## Ordering
```
window → targets/schema → token readiness
  → (optional single unlocked defer + re-check)
  → collector lock → window re-check → readiness re-check → reserve marker
  → provider I/O → store
```

## Statuses (counts only; no secrets)
| Status | Marker | Meaning |
|--------|--------|---------|
| `TOKEN_NOT_READY_GAP` | no | Gap still active after policy bound |
| `TOKEN_NOT_READY_DENIED` | no | Flag/cap/state/window edge (incl. noon) |
| `STOPPED_ON_ERROR` | yes | Post-marker failure; no auto retry |

## Timeout budget (`MAX_DEFER` vs `TimeoutStartSec`)
| Piece | Bound |
|-------|-------|
| Unlocked token-gap defer | ≤ 600s (`MAX_DEFER_SECONDS`) |
| Inter-target pacing | 14 × 2.0s = 28s for 15 instruments |
| Quote + DB per target | variable; budget assumes minutes of headroom |
| systemd `TimeoutStartSec` | **20min** |
| In-container `timeout` | **19min** + 30s kill-after |
| Host `docker exec` client timeout | 19min + 30s + 15s slack |

Rationale: 600s defer + pacing + 15-target I/O fits under ~15min in normal conditions; 20min leaves margin. The wrapper runs `timeout --kill-after=30s 1140s python -m app.md06_daily_collector ...` inside the backend container so SIGTERM/KILL reach the collector even if systemd later kills the host `docker exec` client (which does not reliably stop container-side work). Host client timeout is a secondary bound. If the inner timeout fires after a marker was reserved, the day stays burned (`STOPPED_ON_ERROR` / incomplete) — durable markers are not deleted.

## Residual TOCTOU (collector lock vs KIS lock / MD05)
- `md06-collector.lock` serializes KR/US auto collectors only. Manual MD05 does **not** take that lock.
- Readiness releases the KIS flock before marker reservation and before `call_quote`. Between those points MD05 (or another process) may consume quota, hit quote rate limits, or (with separate approval) attempt token issue.
- Mitigations kept: under-lock readiness re-check before marker; `call_quote` fail-closed on cap / issue-gap / rate-limit / missing-token; post-marker failures remain `STOPPED_ON_ERROR` with no auto retry.
- Residual limit: a readiness `TOKEN_USABLE`/`TOKEN_ISSUABLE` verdict can still race with MD05 so the first collect quote fails after the marker is written — that burns the day by design. Holding the KIS flock across defer/marker would block manual MD05 and is rejected.

## Ops notes
- 2026-12-01 KR/US first auto collection PASS; SIG01 populated chart PASS.
- 2026-12-02 KR failed with marker reserved under pre-MD06D marker-before-issueability ordering (`TOKEN_EXPIRED_BLOCKED_BY_24H_ISSUE_GAP` diagnosis). Existing 12-02 marker must **not** be deleted by this change.
- Merge/deploy/pin update and timer reactivation remain separate approvals.
