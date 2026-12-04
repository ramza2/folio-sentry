# MD08C4-A — MiniPC offline ops wiring (paths, RO projection, observation)

Status: **offline wiring only** (Draft). Default OFF.
`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` retained.
No MiniPC install/enable, no live KIS/token, no DB migration, no deploy,
no main merge, no trade signals/alerts.

Base gate: `main@e66644c` + Hosted CI **#440** SUCCESS; branch CI **#441** SUCCESS
on initial wiring. Follow-up boundary fixes land on the same Draft PR #61.

Related design (store, read-only):
`md08c3-minipc-readonly-preflight.md`,
`md08c3-containment-activation-design.md`.

---

## What this PR delivers

| Area | Deliverable |
|------|-------------|
| Path contracts | Host `~/.local/state/folio-sentry/{kis-shared,md08-progress,md06-ro-projection}` ↔ container `/run/kis-state`, `/run/md08-progress`, `/run/md06-ro`; secrets `/run/kis/appkey\|appsecret`. Reject `/run/foliosentry/**`, `/var/foliosentry/**`. |
| MD06 RO projection | **Complete 3-file generation** + `md06-ro-generation.json` digests; atomic publish; source double-read change detect; never mutates MD06 originals; fail closed / invalidate generation on partial failure. |
| Observation writer | Stdlib-only host path; parses usec **and** human `NextElapseRealtime` (e.g. `Tue 2026-12-01 07:00:00 KST`, `n/a`); missing Id/state → UNCLEAR; **never invents** next-fire for enabled timers. |
| Backup guard | Missing/unknown/running/**imminent (≤5m)** → MD08 start blocked (UNCLEAR). **Pre-HTTP re-check immediately before collect remains a C4-B/C5 required condition** (this writer alone is not that gate). |
| Linked refresh | `refresh_projection_and_observation`: projection failure invalidates observation; observation failure invalidates generation — stale KNOWN obs cannot authorize collection. |
| Compose | `compose.md08.yml` backend progress **RO** only; no Docker socket; no full config mount. |
| Wrapper | `run-md08-long-history.py` path-aligned but **`collect-window` hard-blocked until C4-B**. |

## Explicitly deferred to MD08C4-B / C5

- Dedicated one-shot collector image/compose (RW progress, `/run/md06-ro` mount).
- Unblocking docker-exec / collector `collect-window`.
- **Immediate pre-HTTP backup/MD06 re-validation** at collect start (C4-B/C5 must implement; C4-A observation freshness ≤60s is not sufficient alone).
- Installing/enabling observation writer or projection publisher on MiniPC.
- Live HTTPS activation flip; cgroup containment PASS claims.

## Path contract

| Role | Host | Container |
|------|------|-----------|
| KIS shared (locks/markers/obs) | `~/.local/state/folio-sentry/kis-shared` | `/run/kis-state` (RW; existing MD05) |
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

## Modules / scripts / templates

- `backend/app/md08_path_contracts.py`
- `backend/app/md08_md06_ro_projection.py`
- `backend/app/md08_md06_observation_writer.py` (stdlib-only imports)
- `backend/app/md08_md06_ops_refresh.py` (linked refresh)
- `scripts/md06-ro-projection-publish.py` (`--with-observation`)
- `scripts/md06-host-observation-writer.py`
- `ops/systemd/foliosentry-md06-observation.{service,timer}` (**templates only**)
- Tests: `backend/tests/test_md08c4a_runtime_wiring.py`

## Unverified on MiniPC (by design)

- Actual observation freshness under load
- Projection publisher / writer unit install
- Collector containment / live HTTPS
- Backup-vs-MD08 priority timing in production
- Pre-HTTP re-check (C4-B/C5)

Merge of this Draft does **not** authorize ops changes.
