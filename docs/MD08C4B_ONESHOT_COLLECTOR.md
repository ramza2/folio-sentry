# MD08C4-B — Dedicated Oneshot Collector (offline)

Status: **offline / Draft**. Default OFF.
`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` retained.
`MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED=True` — real host ops `docker run` blocked.
`MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5=True` — unlock is **C5**, not C4-C.
Backend docker-exec `collect-window` remains blocked.

No live KIS/token, no ops DB/file mounts, no systemd install, no activation flip,
no main merge, no deploy, no new dependencies.

Base: `main@9a3b112` + CI **#445**. Draft **#62** follow-ups through C4-B2
synthetic Docker execution wiring on MiniPC scratch only.

Related: `docs/MD08C4A_RUNTIME_WIRING.md`.

---

## Contracts (this PR)

| Area | Behavior |
|------|----------|
| Backup | `--backup-fixture` **or** `--use-systemctl-backup` with `observe_backup_guard(show=default_systemctl_show, now=…)` — no KNOWN placeholder |
| Mounts | `validate_mount_plan` **before** common flock create/open |
| Snapshot | Host binds digest; PID1 `load_and_bind_linked_snapshot_for_worker` once; **worker re-validates same digest/payload**; mismatch → fail; no second-mix |
| Wall clock | `resolve_ops_wall_clock` in PID1 **only** when `SYNTHETIC_INTEGRATION=yes`; missing clock → fail closed |
| SQLite | Scratch `progress/synthetic.sqlite` + `ENV_SYNTHETIC_SQLITE`; synthetic **never** falls back to production DB |
| Plan/start | Synthetic PID1 runs plan-create + start against scratch SQLite before isolated collect-window |
| PDEATHSIG | Race check compares `getppid()` before/after `prctl` (not `==1`) so container PID1 supervisors do not false-kill workers |
| Argv | Dockerfile ENTRYPOINT owns module; docker argv = argparse only + bound digest/SQLite/wall-clock env + `--tmpfs /tmp` |
| Harness | In-process + `build_synthetic_docker_procedure` + **`execute_synthetic_docker_collect`** (unique image/label; network=none). Ops launcher still blocked |
| C4-C | T1–T14 full fault injection. Ops launcher activation = **C5** |

## T1–T14

| Case | This PR |
|------|---------|
| T1–T3, T6 | **N/A** — deferred to C4-C Docker containment |
| T4–T5, T7–T14 | **PASS_UNIT** — not Docker containment PASS |
| Synthetic collect-window (happy path) | **PASS** when MiniPC/CI executes `execute_synthetic_docker_collect` (evidence required) |

## C4-B2 synthetic Docker execution

1. Scratch workspace only (never `~/.local/state/folio-sentry` / `~/.config/folio-sentry`).
2. Unique image tag/labels `foliosentry.md08c4b=*`.
3. `network=none`, dummy 0600 credentials, RO projection + RW kis-shared/progress.
4. Fixed `SYNTHETIC_WALL_CLOCK` shared host→PID1→worker.
5. One successful synthetic collect-window; cleanup only after container/image
   ID + exact name + `foliosentry.md08c4b`/`run_id` label match (no name-only
   `docker rm -f`); mismatch/inspect failure → explicit FAIL; residual check.
   Container `.Id` = 64-hex (no `sha256:`); image `.Id` / container `.Image` =
   `sha256:`+64-hex; compare full IDs only (no prefix).
6. Negative: missing clock, digest mismatch, SQLite missing, synthetic+ops-live mix;
   mocked cleanup rejects foreign tag/name and never deletes unverified assets.
7. `execute_cleanup_identity_smoke` — unique labeled network=none create→cleanup
   residual-empty proof (MiniPC; does not re-run collect-window).

## Explicit non-goals

Live KIS / ops changes / main merge / deploy / new deps / claiming T1–T14 containment PASS /
flipping ops launcher or LIVE_HTTPS.
