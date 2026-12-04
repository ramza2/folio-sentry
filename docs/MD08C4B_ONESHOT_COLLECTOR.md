# MD08C4-B — Dedicated Oneshot Collector (offline)

Status: **offline / Draft**. Default OFF.
`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` retained.
`MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED=True` — real host `docker run` blocked.
`MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5=True` — unlock is **C5**, not C4-C.
Backend docker-exec `collect-window` remains blocked.

No MiniPC access, no live KIS/token, no ops DB/file mounts, no systemd install,
no activation flip, no main merge, no deploy, no new dependencies.

Base: `main@9a3b112` + CI **#445**. Draft **#62** follow-ups after CI **#446**/`d62a8df`
and CI **#447**/`2f486b2`.

Related: `docs/MD08C4A_RUNTIME_WIRING.md`.

---

## Contracts (this PR)

| Area | Behavior |
|------|----------|
| Backup | `--backup-fixture` **or** `--use-systemctl-backup` with `observe_backup_guard(show=default_systemctl_show, now=…)` — no KNOWN placeholder |
| Mounts | `validate_mount_plan` **before** common flock create/open |
| Snapshot | Host binds digest; PID1 `load_and_bind_linked_snapshot_for_worker` once; mismatch → fail; no second-mix reload |
| Argv | Dockerfile ENTRYPOINT owns module; docker argv = argparse only + bound digest env |
| Harness | In-process (no pytest monkeypatch) + `build_synthetic_docker_procedure` (argv/identity/cleanup). Cloud Docker unexecuted = **N/A** |
| C4-C | Synthetic verification only. Ops launcher activation = **C5** |

## T1–T14

| Case | Cloud |
|------|-------|
| T1–T3, T6 | **N_A_DOCKER_C4C** — not claimed by unit PASS |
| T4–T5, T7–T14 | **PASS_UNIT** — not Docker containment PASS |

## Explicit non-goals

MiniPC / live KIS / ops changes / main merge / deploy / new deps / containment PASS in Cloud.
