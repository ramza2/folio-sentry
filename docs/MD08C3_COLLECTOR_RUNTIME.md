# MD08C3 — Collector CLI, HTTPS adapter & process safety (default OFF)

Status: **collector CLI + real HTTPS adapter + process hard timeout** (final
execution-boundary remediation V3). Default OFF. No MiniPC ops install/timer
registration, no live KIS/token by merge, no DB migration, no deploy, no main
merge, no trade signals/alerts.

Base: `main@e87d8b7d2c0713ff6bf0c03e3a2eace0fb9ee08e` (MD08C2 PR **#57** merge).

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`,
`docs/MD08B1_LONG_HISTORY_PLANNER.md`, `docs/MD08B2_SIG03_READ_SNAPSHOT.md`,
`docs/MD08C1_EXECUTION_SAFETY.md`, `docs/MD08C2_COLLECTOR_PERSISTENCE.md`.

---

## What this PR verifies vs what remains unverified

| Verified in MD08C3 (Cloud / synthetic / real local process) | Unverified — **MiniPC read-only preflight required** |
|------------------------------------------------------------|------------------------------------------------------|
| Supervisor auth via **inherited sealed pipe FD** (env token length alone rejected); bare permit / arbitrary env / direct live adapter bypass negative tests | Live MiniPC KIS / new token |
| Process isolation: real subprocess TERM→KILL; descendant reap; stdout cap; parent SIGTERM; parent SIGKILL→PDEATHSIG child death; PDEATHSIG setup fail-closed; worker flock reclaim; durable intent + explicit recover | **Full cgroup containment** (`C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD=False`) |
| Hard timeout ≤90s (< MD06 120s headroom); host wrapper outer `timeout(1)` + inner isolation | Host systemd unit install/activate |
| MD06 observation file delivery contract in existing private shared-state dir (`md06-host-observation.json`); freshness/perms/both markets; default ops provider reads it; timer≠service | Live systemd timer/service observation on MiniPC; host↔container mount path confirmation |
| HTTPS: absolute phase *budgets* + overall deadline via socket timeout + monotonic checks; Content-Type; real loopback delayed/trickle; path/TR/pilot RAW binding. **`PHASE_KERNEL_HARD_CUT_VERIFIED=False`** — do not claim kernel mid-read hard-cut PASS | Real outbound KIS TLS RTT |
| `plan` preview vs `plan-create`; `--isolated` approval-env conflict guard | Production wrapper enablement |
| **Real subprocess** CLI→`--isolated`→FD seal→worker→C1/C2→sqlite progress (synthetic transport only; KIS outbound 0) | Ops activation / first live window |
| C1/C2/B1/B2/MD05/MD06D/SIG contracts preserved; isolated PG resolve; workflow step | — |

**Cloud verification ≠ MiniPC ops wiring.** Merge does not authorize live collection.

---

## Supervisor authentication (V3)

1. Supervisor mints a permit and **seals** it into an anonymous pipe.
2. Child inherits the read FD via `pass_fds`; `FOLIOSENTRY_MD08_C3_SUPERVISOR_FD` names that FD.
3. Worker **adopts** the permit by reading the pipe (`fd_adopted=True`).
4. Env token (`FOLIOSENTRY_MD08_C3_SUPERVISOR_PERMIT`) is diagnostic only — **never** sufficient alone.
5. Hand-built `SupervisorPermit(..., fd_adopted=False)` is rejected.

---

## Process / PDEATHSIG

- Child `preexec` installs `PR_SET_PDEATHSIG=SIGKILL`; failure → exit `79` →
  `MD08_C3_PDEATHSIG_SETUP_FAILED` (fail closed).
- Parent-death race after fork: if `getppid()==1`, child SIGKILLs self.
- Cloud does **not** prove complete cgroup containment →
  `C3_MINIPC_CGROUP_PREFLIGHT_REQUIRED=True`.

---

## MD06 host→container observation delivery

- File: `<md06-state-dir>/md06-host-observation.json` (schema
  `MD08C3_MD06_OBS_FILE_V1`, 0600, both KR+US, freshness ≤60s).
- Reuses the existing private MD06 shared-state directory (no new ops mounts
  by this PR).
- Default `Md06RealtimeScheduleProvider` loads this file when no test
  `timer_facts` override is injected; missing/stale/bad → UNCLEAR.
- Host wrapper validates and forwards the file when present; it does **not**
  invent timer facts. Live `systemctl` collection = MiniPC preflight.
- KIS credentials: existing absolute 0600 paths
  (`~/.config/folio-sentry/kis_appkey` / `kis_appsecret`) +
  `KisCredentials.from_private_files` policy.

---

## HTTPS honesty

| Claim | Status |
|-------|--------|
| Phase budgets applied (connect/response/body) via `settimeout` + overall remaining | **True** (`PHASE_BUDGETS_APPLIED`) |
| Kernel-level mid-read hard cut independent of socket stack | **False** (`PHASE_KERNEL_HARD_CUT_VERIFIED`) |
| Overall deadline + cancel closes connection | Verified (incl. real loopback delayed/trickle) |

---

## C2 / C3 live-activation gates

| Gate | Status |
|------|--------|
| Finite in-flight transport timeout + cancel/wait-until-exit (C2) | Implemented |
| Process hard timeout + PDEATHSIG fail-closed (C3) | Implemented |
| Supervisor FD auth (C3) | Implemented |
| Live HTTPS / MiniPC enablement | Default blocked; separate owner approval |

Flags (all default `no` / empty):
- `FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED`
- `FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED`
- `FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED`
- `FOLIOSENTRY_MD08_OWNER_APPROVAL_ID`
- `FOLIOSENTRY_MD08_PROCESS_HARD_TIMEOUT_SECONDS` (≤90)
- `FOLIOSENTRY_MD08_C3_SUPERVISOR_FD` (worker-inherited only)
- `FOLIOSENTRY_MD08_MD06_OBSERVATION_FILE` (optional override)
- `FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION` / `..._SQLITE_PATH` (test only)

No new runtime dependencies. No FastAPI routes. No Alembic migration.

---

## CLI

```text
python -m app.md08_collector_cli plan|plan-create|status|start|pause|resume|recover|cancel|collect-window
  --approval-id <id> [--confirm-owner-command] [--instrument KR:005930|US:AAPL]
  [--isolated] [--hard-timeout-seconds N]
```

- `plan`: read-only preview. `plan-create`: durable job.
- `collect-window` requires `--isolated` (parent seals FD) or worker with inherited FD.
- Live path still needs ops live approval + private credential files.

---

## MiniPC read-only preflight checklist (not done by this PR)

1. cgroup / process containment for docker-exec + nested worker sessions
2. systemd timer/service ActiveState + next-fire observation → write
   `md06-host-observation.json` into the mounted kis-shared dir
3. Mount/path confirmation for observation file + KIS secret RO binds
4. Permission 0700/0600 ownership for state/progress/secrets

## Out of scope / forbidden

Live KIS/token, MiniPC ops/DB changes, migration, service/timer activate,
new dependencies, main merge, deploy, trade signals/alerts.
