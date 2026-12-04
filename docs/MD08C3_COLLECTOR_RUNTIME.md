# MD08C3 — Collector CLI, HTTPS adapter & process safety (default OFF)

Status: **offline collector runtime** (final closeout). Default OFF.
`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` — real MD08→KIS HTTPS cannot be
unlocked by env/permit/`outbound_enabled` alone. Synthetic/loopback tests OK.
No MiniPC ops install/timer registration, no live KIS/token by merge, no DB
migration, no deploy, no main merge, no trade signals/alerts.

Base: `main@e87d8b7d2c0713ff6bf0c03e3a2eace0fb9ee08e` (MD08C2 PR **#57** merge).

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`,
`docs/MD08B1_LONG_HISTORY_PLANNER.md`, `docs/MD08B2_SIG03_READ_SNAPSHOT.md`,
`docs/MD08C1_EXECUTION_SAFETY.md`, `docs/MD08C2_COLLECTOR_PERSISTENCE.md`.

---

## What this PR verifies vs what remains unverified

| Verified in MD08C3 (Cloud / synthetic / real local process) | Unverified — **MiniPC read-only preflight required** |
|------------------------------------------------------------|------------------------------------------------------|
| Supervisor **sealed pipe FD** required (env token alone rejected); `fd_adopted` is **not** full OS authentication | Live MiniPC KIS / new token; activation PR |
| Process isolation tests (TERM→KILL, descendant, stdout, parent signals, PDEATHSIG setup fail-closed, flock reclaim) | **cgroup containment** + production parent-death containment (activation required) |
| Hard timeout ≤90s; host wrapper timeout group alignment | Host systemd unit install/activate |
| MD06 observation **file contract** (schema/freshness/perms/both markets) + default provider wiring | Live systemd observation generation; mount/credential path confirmation |
| HTTPS offline: phase budgets + overall; Content-Type; loopback delayed/trickle; RAW/pilot binding; **real factory hard-blocked** (`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False`) | Real outbound KIS; kernel mid-read hard-cut (`PHASE_KERNEL_HARD_CUT_VERIFIED=False`) |
| `plan` preview vs `plan-create`; subprocess synthetic collect (KIS outbound 0) | Runtime activation gate / first live window |
| MD05/MD06 KIS callers untouched; C1/C2/B/SIG regressions preserved | — |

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
- `FOLIOSENTRY_MD08_C3_SYNTHETIC_WALL_CLOCK` (test only; ISO-8601 **aware** datetime).
  Honored **only** when `SYNTHETIC_INTEGRATION=yes`. Production/default path
  ignores this env so Hosted CI cannot freeze MD06 window policy for live ops.
  Parent observation `written_at` and child controller/provider must share the
  same frozen clock in subprocess synthetic collects.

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

## Activation follow-up (separate PR after MiniPC preflight)

Required before flipping `MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED`:

1. cgroup / process containment for docker-exec + nested worker sessions
2. Prove supervisor↔worker execution relationship beyond `fd_adopted` assertion
3. systemd timer/service/next-fire → write `md06-host-observation.json`
4. Mount/path confirmation for observation file + KIS secret RO binds
5. Runtime activation gate review (env + constant + owner approval)

## Out of scope / forbidden in this PR

Live KIS/token, MiniPC ops/DB changes, migration, service/timer activate,
new dependencies, main merge, deploy, trade signals/alerts,
`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=True`.
