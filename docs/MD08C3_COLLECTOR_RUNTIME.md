# MD08C3 — Collector CLI, HTTPS adapter & process safety (default OFF)

Status: **collector CLI + real HTTPS adapter + process hard timeout**. Default
OFF. No MiniPC ops install/timer registration, no live KIS/token by merge, no
DB migration, no deploy, no main merge, no trade signals/alerts.

Base: `main@e87d8b7d2c0713ff6bf0c03e3a2eace0fb9ee08e` (MD08C2 PR **#57** merge;
reported hosted CI success on that lineage is separate from this Draft).

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`,
`docs/MD08B1_LONG_HISTORY_PLANNER.md`, `docs/MD08B2_SIG03_READ_SNAPSHOT.md`,
`docs/MD08C1_EXECUTION_SAFETY.md`, `docs/MD08C2_COLLECTOR_PERSISTENCE.md`.

---

## What this PR verifies vs what remains unverified

| Verified in MD08C3 (Cloud / synthetic) | Unverified / deferred |
|----------------------------------------|------------------------|
| Real `Md08KisHttpsAdapter`: fixed host/path/TR allowlist, RAW/pilot binding, no redirects, size limit; connect/response/body **and** overall deadline; cancel closes connection | Live MiniPC KIS calls / new token |
| Process isolation hard timeout: TERM→KILL, confirm child/process-group exit; flock not released while cancel-unresponsive worker alive; intent preserved across parent crash/timeout (explicit recover only) | Host systemd unit install/activate |
| C1/C2 gates wired to **runtime env + owner approval id** (not constants alone); default OFF; `ops_live_https_authorized()` false unless verified envs set | Separate owner ops activation on MiniPC |
| Owner CLI: plan/status/start/pause/resume/recover/cancel; read-only plan/status; explicit approval id + fixed pilot scope; no auto retry/schedule | Production wrapper enablement |
| MD06 KR/US observation adapter: schedule/status/timer facts, TZ/DST next-fire, freshness; missing/stale/unclear fail-closed; **own lock ≠ MD06 running** | Live systemd timer observation on MiniPC |
| Shared state path/perms validation; same MD06 lock/ledger; MD06 markers immutable | — |
| DB session_factory resolver: only 005930/XKRX/KRW + AAPL/XNAS/USD; ops path blocks FakeStore/arbitrary resolver/transport | Ops DB identity on MiniPC |
| Durable intent, cap40, MD06 reservation, replay max3, bounded slice preserved | — |
| `compose.md08.yml` + `scripts/run-md08-long-history.py` default-off runbook only | Ops install / timer registration |
| Status/counts/safe error codes only | — |

**Cloud verification ≠ MiniPC ops wiring.** Merge does not authorize live collection.

---

## C2 / C3 live-activation gates

| Gate | Owner | Status |
|------|-------|--------|
| Finite in-flight transport timeout + cancel/wait-until-exit | MD08C2 | **Implemented** |
| Process **hard timeout** (TERM→KILL, group exit) | **MD08C3** | **Implemented** |
| Live `Md08KisHttpsAdapter` / MiniPC enablement | C3 code + **separate ops approval** | **Default blocked** |
| Runtime env: `FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED=yes` AND `FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED=yes` AND non-empty `FOLIOSENTRY_MD08_OWNER_APPROVAL_ID` | Owner | **Not set by this PR** |

`C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED=True`,
`live_activation_timeouts_ready()→True` when C2+C3 flags hold,
`LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE=False`,
`ops_live_https_authorized()→False` unless verified envs are present.

---

## Modules

| File | Role |
|------|------|
| `backend/app/md08_https_adapter.py` | Real KIS HTTPS adapter (phase + overall deadlines) |
| `backend/app/md08_process_isolation.py` | Process hard timeout TERM→KILL |
| `backend/app/md08_md06_observation.py` | MD06 schedule/timer/window observer |
| `backend/app/md08_instrument_resolve.py` | DB pilot identity via session_factory |
| `backend/app/md08_collector_runtime.py` | Ops bundle + gate wiring |
| `backend/app/md08_collector_cli.py` | Owner CLI entry |
| `compose.md08.yml` | Default-off overlay |
| `scripts/run-md08-long-history.py` | Host wrapper (not installed) |
| `backend/tests/test_md08_collector_runtime.py` | Synthetic / mock tests |
| `docs/MD08C3_COLLECTOR_RUNTIME.md` | This document |

Flags (all default `no` / empty):
- `FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED`
- `FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED`
- `FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED`
- `FOLIOSENTRY_MD08_OWNER_APPROVAL_ID`
- `FOLIOSENTRY_MD08_PROCESS_HARD_TIMEOUT_SECONDS` (default 120)

No new runtime dependencies. No FastAPI routes. No Alembic migration.

---

## Process hard timeout contract

1. Parent spawns child in a new session/process group.
2. On overrun: SIGTERM → grace → SIGKILL → wait until PID and PGID exit.
3. If the group cannot be confirmed dead →
   `MD08_C3_CANCEL_UNRESPONSIVE_WORKER_ALIVE` (fail closed; do not release
   shared flocks).
4. Durable HTTP intent survives process exit; only explicit `recover` /
   `resume` may continue. No auto-retry on hard error.

---

## CLI

```text
python -m app.md08_collector_cli plan|status|start|pause|resume|recover|cancel
  --approval-id <id> [--confirm-owner-command] [--instrument KR:005930|US:AAPL]
```

- `plan` / `status`: read-only (plan writes progress job file only).
- Mutating commands require `--confirm-owner-command`.
- `collect-window` remains blocked without separate ops live approval.
- `--isolated` parent path runs start/collect under process hard timeout.

---

## Out of scope / forbidden in this PR

Live KIS/token, MiniPC ops/DB changes, migration, service/timer install or
activate, new dependencies, main merge, deploy, trade signals/alerts,
coverage→COMPLETE, 3Y/5Y expansion.

## Next

Separate owner approval for MiniPC wiring (compose overlay + private env +
optional host wrapper), then a bounded 1Y pilot under MD06 headroom — still
independent of trade/alert policy.
