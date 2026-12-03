# MD08C3 — Collector CLI, HTTPS adapter & process safety (default OFF)

Status: **collector CLI + real HTTPS adapter + process hard timeout** (safety
review remediation V2). Default OFF. No MiniPC ops install/timer registration,
no live KIS/token by merge, no DB migration, no deploy, no main merge, no trade
signals/alerts.

Base: `main@e87d8b7d2c0713ff6bf0c03e3a2eace0fb9ee08e` (MD08C2 PR **#57** merge;
reported hosted CI success on that lineage is separate from this Draft).

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`,
`docs/MD08B1_LONG_HISTORY_PLANNER.md`, `docs/MD08B2_SIG03_READ_SNAPSHOT.md`,
`docs/MD08C1_EXECUTION_SAFETY.md`, `docs/MD08C2_COLLECTOR_PERSISTENCE.md`.

---

## What this PR verifies vs what remains unverified

| Verified in MD08C3 (Cloud / synthetic / real local process) | Unverified / deferred |
|------------------------------------------------------------|------------------------|
| Live collect **only** via supervisor → `--isolated` worker with minted permit; direct `collect_one_window_ops` without permit rejected; marker/env impostor adapters rejected | Live MiniPC KIS / new token |
| Process isolation: real subprocess TERM→KILL; descendant-after-child-exit reap; stdout cap; parent SIGTERM; worker flock reclaim; durable intent + explicit recover | Host systemd unit install/activate; OS-enforced cgroup containment beyond `start_new_session` + `PR_SET_PDEATHSIG` |
| Hard timeout ≤90s (< MD06 120s headroom); grace capped; user/env cannot raise unbounded; host wrapper outer `timeout(1)` + inner isolation both process-group aware | MiniPC host↔container systemd fact delivery (read-only probe separate) |
| MD06 observation V2: timer **enabled** ≠ service **running**; DB active target counts; missing/stale/unknown/disabled/bad next-fire → UNCLEAR; observation freshness (≤60s) ≠ last-status 36h | Live systemd timer observation on MiniPC |
| HTTPS adapter: absolute connect/headers/body + overall deadlines; Content-Type required; delayed/trickle timeout via injected factory; cancel closes connection; fixed host/path/TR/RAW/pilot | Real outbound KIS TLS RTT |
| `plan` = read-only preview; `plan-create` = mutating durable job (confirm + enabled); `--isolated` never overwrites mismatched approval env | Production wrapper enablement |
| Synthetic supervised path: permit → C1/C2 → empty sqlite commit → advance (no live HTTPS) | Ops activation / first live window |
| C1/C2/B1/B2/MD05/MD06D/SIG contracts preserved; isolated PG resolve script; workflow step present | Hosted CI result for *this* push (recorded after run) |

**Cloud verification ≠ MiniPC ops wiring.** Merge does not authorize live collection.

---

## C2 / C3 live-activation gates

| Gate | Owner | Status |
|------|-------|--------|
| Finite in-flight transport timeout + cancel/wait-until-exit | MD08C2 | **Implemented** |
| Process **hard timeout** (TERM→KILL, group exit, MD06 headroom clamp) | **MD08C3** | **Implemented** |
| Supervisor-only live/synthetic collect | **MD08C3** | **Implemented** |
| Live `Md08KisHttpsAdapter` / MiniPC enablement | C3 code + **separate ops approval** | **Default blocked** |
| Runtime env: `FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED=yes` AND `FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED=yes` AND non-empty `FOLIOSENTRY_MD08_OWNER_APPROVAL_ID` | Owner | **Not set by this PR** |

`C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED=True`,
`live_activation_timeouts_ready()→True` when C2+C3 flags hold,
`LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE=False`,
`ops_live_https_authorized()→False` unless verified envs are present.
`MAX_HARD_TIMEOUT_SECONDS=90` (< `MD06_HEADROOM_SECONDS=120`).

---

## Modules

| File | Role |
|------|------|
| `backend/app/md08_https_adapter.py` | Real KIS HTTPS adapter (phase + overall deadlines) |
| `backend/app/md08_process_isolation.py` | Process hard timeout TERM→KILL + group/descendant reap |
| `backend/app/md08_md06_observation.py` | MD06 schedule/timer/service/window observer V2 |
| `backend/app/md08_instrument_resolve.py` | DB pilot identity via session_factory |
| `backend/app/md08_collector_runtime.py` | Ops bundle + supervisor permit + plan preview/create |
| `backend/app/md08_collector_cli.py` | Owner CLI entry |
| `compose.md08.yml` | Default-off overlay (hard timeout default 90) |
| `scripts/run-md08-long-history.py` | Host wrapper (not installed; always `--isolated` for collect/start) |
| `backend/tests/test_md08_collector_runtime.py` | Real process + synthetic supervised tests |
| `docs/MD08C3_COLLECTOR_RUNTIME.md` | This document |

Flags (all default `no` / empty):
- `FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED`
- `FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED`
- `FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED`
- `FOLIOSENTRY_MD08_OWNER_APPROVAL_ID`
- `FOLIOSENTRY_MD08_PROCESS_HARD_TIMEOUT_SECONDS` (default/clamp ≤90)
- `FOLIOSENTRY_MD08_C3_SUPERVISOR_PERMIT` (worker-injected only)
- `FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION` (test harness only; never with ops live)

No new runtime dependencies. No FastAPI routes. No Alembic migration.

---

## Process hard timeout contract

1. Parent spawns child in a new session/process group (`start_new_session`) and
   requests Linux `PR_SET_PDEATHSIG=SIGKILL`.
2. On overrun or parent SIGTERM/SIGINT: SIGTERM → grace (≤5s) → SIGKILL → wait
   until PID and process-group members (incl. descendants; zombies ignored) exit.
3. Stdout drained with a hard byte cap (pipe fill must not hang the parent).
4. If the group cannot be confirmed dead →
   `MD08_C3_CANCEL_UNRESPONSIVE_WORKER_ALIVE` (fail closed; do not release
   shared flocks).
5. Requested hard timeout **cannot exceed** `MAX_HARD_TIMEOUT_SECONDS` (90);
   infinity / ≤0 rejected. Host wrapper uses the same inner cap plus outer
   `timeout(1)` headroom — not an unbounded override.
6. Durable HTTP intent survives process exit; only explicit `recover` /
   `resume` may continue. No auto-retry on hard error.

---

## CLI

```text
python -m app.md08_collector_cli plan|plan-create|status|start|pause|resume|recover|cancel|collect-window
  --approval-id <id> [--confirm-owner-command] [--instrument KR:005930|US:AAPL]
  [--isolated] [--hard-timeout-seconds N]
```

- `plan`: **read-only** window preview (`DURABLE=no`); no progress write.
- `plan-create`: mutating durable job (`--confirm-owner-command` + enabled).
- Mutating commands require `--confirm-owner-command`.
- `collect-window` **requires** supervisor path (`--isolated` parent or
  worker env permit). Direct call without permit → `MD08_C3_SUPERVISOR_REQUIRED`.
- `--isolated` never overwrites a pre-set mismatched
  `FOLIOSENTRY_MD08_OWNER_APPROVAL_ID`.
- Live HTTPS still blocked without separate ops live approval.

---

## Out of scope / forbidden in this PR

Live KIS/token, MiniPC ops/DB changes, migration, service/timer install or
activate, new dependencies, main merge, deploy, trade signals/alerts,
coverage→COMPLETE, 3Y/5Y expansion.

## Next

Separate owner approval for MiniPC wiring (compose overlay + private env +
optional host wrapper), then a bounded 1Y pilot under MD06 headroom — still
independent of trade/alert policy.
