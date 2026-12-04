# MD08C4-B — Dedicated Oneshot Collector (offline)

Status: **offline / Draft**. Default OFF.
`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` retained.
`MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED=True` — real host `docker run` blocked.
Backend docker-exec `collect-window` remains blocked
(`MD08_C4A_COLLECT_WINDOW_BLOCKED_UNTIL_C4B`).

No MiniPC access, no live KIS/token, no ops DB/file mounts, no systemd install,
no activation flip, no main merge, no deploy, no new dependencies.

Base gate: `main@9a3b112` + Hosted CI **#445** 8/8 PASS (PR #61 merged).

Related: `docs/MD08C4A_RUNTIME_WIRING.md`, store design
`md08c3-containment-activation-design.md` (T1–T14).

---

## What this PR delivers

| Area | Deliverable |
|------|-------------|
| Oneshot contracts | `backend/app/md08_c4b_oneshot.py` — mount identity **before** mkdir/cleanup; linked ops snapshot (projection + ops-link + observation, same generation, no re-read mix); run budget vs MD06 120s headroom; exclusive run lock; docker argv builder (no sock); ops launcher assert blocked. |
| PID1 entrypoint | `backend/app/md08_c4b_entrypoint.py` — seal supervisor FD → isolated `collect-window` worker via C3 TERM→KILL; reject synthetic clock mix unless harness flag. |
| Image / compose | `backend/Dockerfile.md08c4b`, `compose.md08c4b.yml` — profile `md08c4b-oneshot`, `restart: "no"`, non-root, read-only rootfs, `cap_drop: ALL`, `no-new-privileges`, CPU/mem/pids limits, `network_mode: none` for synthetic. |
| Host launcher | `scripts/run-md08-oneshot-collector.py` — approval + image digest + path validation + pre-launch revalidate; `--print-argv-only` default; `--allow-execute` still fail-closed. |
| Harness matrix | `backend/app/md08_c4b_harness.py` — T1–T14; Cloud PASS for unit-covered cases; T1/T2/T3/T6 → **N/A → C4-C**. |
| Mounts (C4-A) | kis-shared RW `/run/kis-state`, md06-ro RO `/run/md06-ro`, progress RW `/run/md08-progress` (backend stays RO via `compose.md08.yml`), secrets RO `/run/kis/appkey\|appsecret`. |
| Safety | Path validate before mutate; same-snapshot consume; pre-start backup + observation freshness + MD06 headroom recheck; synthetic/ops env mix forbidden; KIS lock/ledger/token/intent/DB commit policies unchanged. |

## Explicitly deferred (C4-C / C4-D)

- MiniPC Docker/cgroup containment PASS (T1–T6 live).
- Real `observe_backup_guard(systemctl --user show)` wiring in launcher.
- Unblocking ops launcher constant / live HTTPS activation.
- Unblocking backend docker-exec `collect-window` (dedicated path only).
- systemd oneshot unit install; production image build/push; first live pilot.

## T1–T14 Cloud vs MiniPC

| Case | Cloud | Notes |
|------|-------|-------|
| T1 Parent-death in-ns | N/A → C4-C | Needs dedicated cgroup |
| T2 docker stop mid-worker | N/A → C4-C | Needs Docker daemon |
| T3 Host CLI kill | N/A → C4-C | Needs real client lifecycle |
| T4 Inner hard timeout TERM→KILL | PASS (unit) | Reuses C3 process isolation |
| T5 Nested descendant kill | PASS (unit) | Reuses C3 |
| T6 Cgroup empty after stop | N/A → C4-C | `C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD=False` |
| T7 md06-collector.lock | PASS (unit) | Shared lock root preserved |
| T8 Progress flock reclaim | PASS (unit) | Progress store contracts |
| T9 HTTP intent after kill | PASS (unit) | C1/C2 unchanged |
| T10 Timeout ≠ coverage | PASS (unit) | Intent preserved |
| T11 Restart forbidden | PASS | `restart=no` + compose |
| T12 Path contract negative | PASS | C4-B validate_mount_plan |
| T13 network=none + LIVE_HTTPS | PASS | Plan + constant |
| T14 PDEATHSIG fail-closed | PASS (unit) | C3 exit code |

**Containment PASS forbidden** until MiniPC proves T1–T6 and orphans absent.

### MiniPC procedure (owner-run; not executed by this PR)

1. Build/load collector image offline; pin sha256 privately.
2. Scratch dirs (0700) for kis-state / md06-ro / md08-progress; never production mounts for destructive lock tests.
3. Publish RO projection + linked observation; write ops-link.
4. `docker run --network=none` with C4-B mount plan (unique `--name` + labels).
5. Execute T1–T14; refuse containment PASS until T1–T6 and T7–T11 PASS.
6. Confirm container absent (`docker ps -a`) and no orphan PIDs before PASS.
7. Keep `MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED` until C4-C activation PR.

## Modules

- `backend/app/md08_c4b_oneshot.py`
- `backend/app/md08_c4b_entrypoint.py`
- `backend/app/md08_c4b_harness.py`
- `backend/Dockerfile.md08c4b`
- `compose.md08c4b.yml`
- `scripts/run-md08-oneshot-collector.py`
- Tests: `backend/tests/test_md08c4b_oneshot_collector.py`

## C4-C execution conditions (gate)

1. This Draft merged + Hosted CI PASS.
2. MiniPC scratch harness T1–T14 PASS with orphan-absent proof.
3. Owner approval to flip `MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED` in a **separate** PR.
4. Separate approval for live HTTPS (`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED`) and any token/budget spend.
5. Backend progress RO + MD05/MD06/SIG overlays preserved; no docker.sock; no full config mount.

Merge of this Draft does **not** authorize ops changes.
