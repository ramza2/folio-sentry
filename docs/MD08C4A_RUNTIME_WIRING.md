# MD08C4-A — MiniPC offline ops wiring (paths, RO projection, observation)

Status: **merged on main** (`9a3b112`, Hosted CI **#445** 8/8 PASS).
Default OFF. `MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` retained.
No MiniPC install/enable, no live KIS/token, no DB migration, no deploy,
no trade signals/alerts from C4-A alone.

Follow-on: **MD08C4-B** dedicated oneshot collector
(`docs/MD08C4B_ONESHOT_COLLECTOR.md`) — docker-exec `collect-window` remains
blocked; ops launcher execution blocked until C4-C.

Related design (store, read-only):
`md08c3-minipc-readonly-preflight.md`,
`md08c3-containment-activation-design.md`.

---

## What this PR delivers

| Area | Deliverable |
|------|-------------|
| Path contracts | Host `~/.local/state/folio-sentry/{kis-shared,md08-progress,md06-ro-projection}` ↔ container `/run/kis-state`, `/run/md08-progress`, `/run/md06-ro`; secrets `/run/kis/appkey\|appsecret`. Reject `/run/foliosentry/**`, `/var/foliosentry/**`. |
| MD06 RO projection | **Complete 3-file generation** + `md06-ro-generation.json` digests; atomic publish; source double-read change detect; never mutates MD06 originals; **foreign files fail closed (never auto-delete)**; reject source=dest / parent-child / symlink alias paths. |
| Same-generation provider | Split-root provider consumes **validated generation payloads in memory** (no post-validation disk re-read mix). |
| Observation writer | Stdlib-only host path; parses usec **and** human `NextElapseRealtime`; missing props → UNCLEAR; **unknown ActiveState/SubState → UNCLEAR**; **never invents** next-fire for enabled timers. |
| Backup guard | Missing/unknown/running/**imminent (≤5m)** → MD08 start blocked (UNCLEAR). **Pre-HTTP re-check immediately before collect remains a C4-B/C5 required condition**. |
| Linked refresh | `refresh_projection_and_observation` + `md06-ops-link.json` ties projection `generation_id` ↔ observation `written_at`; OSError/partial failure invalidates projection+observation+link (stale KNOWN blocked). |
| Stdlib host path | Pure `md08_md06_fs_contract.py`; projection/ops_refresh/writer import **no SQLAlchemy**. Systemd template runs linked refresh (`md06-ro-projection-publish.py --with-observation`). |
| Compose | `compose.md08.yml` backend progress **RO** only; no Docker socket; no full config mount. |
| Wrapper | `run-md08-long-history.py` path-aligned but **`collect-window` hard-blocked until C4-B**. |

## Explicitly deferred

### MD08C4-B / C5
- Dedicated one-shot collector image/compose (RW progress, `/run/md06-ro` mount) — see `docs/MD08C4B_ONESHOT_COLLECTOR.md` (ops launcher still blocked).
- Unblocking docker-exec / collector `collect-window` (C4-C only after containment PASS).
- **Immediate pre-HTTP backup/MD06 re-validation** at collect start (C4-B contracts offline; live MiniPC = C4-C).
- Live HTTPS activation flip; cgroup containment PASS claims.

### MD08C4-C / C4-D (MiniPC compatibility — not claimed by C4-A)
- Actual MiniPC `systemctl --user show` ActiveState/SubState matrix validation against the writer allow-list.
- Observation freshness under real load; timer enablement; projection publisher install.
- Host Python / path / UID mapping acceptance on the production MiniPC.
- Backup-vs-MD08 priority timing in production.

## Path contract

| Role | Host | Container |
|------|------|-----------|
| KIS shared (locks/markers/obs/ops-link) | `~/.local/state/folio-sentry/kis-shared` | `/run/kis-state` (RW; existing MD05) |
| KIS secrets | `~/.config/folio-sentry/kis_appkey\|kis_appsecret` | `/run/kis/appkey\|appsecret` (RO) |
| MD08 progress | `~/.local/state/folio-sentry/md08-progress` | `/run/md08-progress` (backend **RO** in C4-A) |
| MD06 RO projection | `~/.local/state/folio-sentry/md06-ro-projection` | `/run/md06-ro` (collector C4-B) |

UID/GID `1000:1000`, dirs `0700`, files `0600`.

## Observation timer template

`ops/systemd/foliosentry-md06-observation.timer` (not installed by merge):

- `OnActiveSec=30s` — first fire after enable
- `OnUnitActiveSec=30s` — periodic refresh after each oneshot
- `Persistent=false`
- Supports ≤60s observation freshness contract

`foliosentry-md06-observation.service` ExecStart uses **linked refresh**:
`scripts/md06-ro-projection-publish.py --confirm-owner-command --with-observation`

## Modules / scripts / templates

- `backend/app/md08_path_contracts.py`
- `backend/app/md08_md06_fs_contract.py` (stdlib-only pure FS contracts)
- `backend/app/md08_md06_ro_projection.py`
- `backend/app/md08_md06_observation_writer.py` (stdlib-only imports)
- `backend/app/md08_md06_ops_refresh.py` (linked refresh + ops link)
- `scripts/md06-ro-projection-publish.py` (`--with-observation`)
- `scripts/md06-host-observation-writer.py` (observation-only helper retained)
- `ops/systemd/foliosentry-md06-observation.{service,timer}` (**templates only**)
- Tests: `backend/tests/test_md08c4a_runtime_wiring.py`

## Unverified on MiniPC (by design — C4-C/D)

- Actual observation freshness under load
- Projection publisher / writer unit install
- ActiveState/SubState matrix vs writer allow-list
- Collector containment / live HTTPS
- Backup-vs-MD08 priority timing in production
- Pre-HTTP re-check (C4-B/C5)

Merge of this Draft does **not** authorize ops changes.
