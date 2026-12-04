# MD08C4-A — MiniPC offline ops wiring (paths, RO projection, observation)

Status: **offline wiring only** (Draft). Default OFF.
`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` retained.
No MiniPC install/enable, no live KIS/token, no DB migration, no deploy,
no main merge, no trade signals/alerts.

Base gate: `main@e66644c` (synthetic clock determinism) + Hosted CI **#440**
`completed/success` (API-verified).

Related design (store, read-only):
`md08c3-minipc-readonly-preflight.md`,
`md08c3-containment-activation-design.md`.

---

## What this PR delivers

| Area | Deliverable |
|------|-------------|
| Path contracts | Host `~/.local/state/folio-sentry/{kis-shared,md08-progress,md06-ro-projection}` ↔ container `/run/kis-state`, `/run/md08-progress`, `/run/md06-ro`; secrets `/run/kis/appkey\|appsecret`. Reject `/run/foliosentry/**`, `/var/foliosentry/**`. |
| MD06 RO projection | Publisher copies only `md06-schedule.json` + `md06-last-{KR,US}.json` into private projection dir; atomic write; schema/perms/size checks; split from lock root. |
| Observation writer | Injectable `systemctl --user show` → `md06-host-observation.json` (schema V1); 30s timer template; backup-service priority → UNCLEAR; DST/weekend next-fire validation. |
| Compose | `compose.md08.yml` adds **backend progress RO bind only**; no Docker socket; no full config mount. |
| CLI / wrapper | Defaults + `run-md08-long-history.py` aligned to real MiniPC mounts; `--md06-ro-dir` / `--require-split-roots`. |

## Explicitly deferred to MD08C4-B

- Dedicated one-shot collector image/compose (RW progress, `/run/md06-ro` mount).
- Live docker-exec / collector enablement and cgroup containment PASS claims.
- Installing/enabling observation writer or projection publisher on MiniPC.
- Live HTTPS activation flip.

## Path contract

| Role | Host | Container |
|------|------|-----------|
| KIS shared (locks/markers/obs) | `~/.local/state/folio-sentry/kis-shared` | `/run/kis-state` (RW; existing MD05) |
| KIS secrets | `~/.config/folio-sentry/kis_appkey\|kis_appsecret` | `/run/kis/appkey\|appsecret` (RO) |
| MD08 progress | `~/.local/state/folio-sentry/md08-progress` | `/run/md08-progress` (backend **RO** in C4-A) |
| MD06 RO projection | `~/.local/state/folio-sentry/md06-ro-projection` | `/run/md06-ro` (collector C4-B) |

UID/GID `1000:1000`, dirs `0700`, files `0600`.

## Modules / scripts / templates

- `backend/app/md08_path_contracts.py`
- `backend/app/md08_md06_ro_projection.py`
- `backend/app/md08_md06_observation_writer.py`
- `scripts/md06-ro-projection-publish.py`
- `scripts/md06-host-observation-writer.py`
- `ops/systemd/foliosentry-md06-observation.{service,timer}` (**templates only**)
- Tests: `backend/tests/test_md08c4a_runtime_wiring.py`

## Unverified on MiniPC (by design)

- Actual observation freshness under load
- Projection publisher cron/timer install
- Collector containment / live HTTPS
- Backup-vs-MD08 priority in production timing

Merge of this Draft does **not** authorize ops changes.
