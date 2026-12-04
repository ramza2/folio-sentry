# MD08C4-B — Dedicated Oneshot Collector (offline)

Status: **offline / Draft**. Default OFF.
`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` retained.
`MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED=True` — real host `docker run` blocked.
Backend docker-exec `collect-window` remains blocked
(`MD08_C4A_COLLECT_WINDOW_BLOCKED_UNTIL_C4B`).

No MiniPC access, no live KIS/token, no ops DB/file mounts, no systemd install,
no activation flip, no main merge, no deploy, no new dependencies.

Base gate: `main@9a3b112` + Hosted CI **#445** 8/8 PASS (PR #61 merged).
Follow-up on Draft PR **#62** after Hosted CI **#446** 8/8 SUCCESS (`d62a8df`).

Related: `docs/MD08C4A_RUNTIME_WIRING.md`, store design
`md08c3-containment-activation-design.md` (T1–T14).

---

## What this PR delivers

| Area | Deliverable |
|------|-------------|
| Oneshot contracts | `md08_c4b_oneshot.py` — path identity **before** mutate; linked ops snapshot; common **fcntl flock** (no residual on argv-only/blocked exec); run budget vs MD06 headroom; docker argv **without** ENTRYPOINT duplication; label/image/run identity; stop timeout ≥ PID1 budget. |
| PID1 entrypoint | `md08_c4b_entrypoint.py` — seal FD → isolated worker; reject synthetic mix unless harness flag. |
| Image / compose | `Dockerfile.md08c4b` ENTRYPOINT=`python -m app.md08_c4b_entrypoint`; CMD=`--help`. Host argv supplies only argparse flags. `compose.md08c4b.yml` profile `md08c4b-oneshot`, `restart: "no"`, `network_mode: none`, no docker.sock. |
| Host launcher | `scripts/run-md08-oneshot-collector.py` — requires **explicit** `--backup-fixture` **or** `--use-systemctl-backup` (no silent KNOWN placeholder); flock held only during plan; argv-only / blocked-execute leave no residual lock. |
| Snapshot → worker | Same linked snapshot feeds `assert_linked_snapshot_allows_worker` (UNCLEAR / service running / schedule disabled / stale / headroom). |
| Harness | `md08_c4b_harness.py` — temp SQLite + synthetic credentials + fixed clock + plan/start/worker + failure injection + cleanup. Ops paths forbidden. |
| C4-A residual | Linked refresh / RO publish validate path separation **before** mkdir/invalidation/cleanup. |

## T1–T14: unit PASS ≠ containment PASS

| Case | Cloud | Notes |
|------|-------|-------|
| T1–T3, T6 | **N/A → C4-C Docker** | Parent-death, docker stop, host CLI kill, cgroup empty — not claimed by unit tests |
| T4–T5, T7–T14 | **PASS_UNIT** | Process isolation / flock / path / argv contracts — **not** Docker containment PASS |

Containment PASS requires MiniPC Docker proofs for T1–T6 **and** orphan-absent confirmation.

## Backup / MD06 gates

- Backup: fixture schema `MD08C4B_BACKUP_FIXTURE_V1` **or** live `observe_backup_guard` — never invent KNOWN.
- MD06: observation clarity must be KNOWN; service_active blocks; schedule `enabled=true`; stale obs / insufficient headroom / window pressure block.

## C4-C execution conditions

1. Draft #62 merged + Hosted CI PASS.
2. MiniPC scratch harness T1–T14 with Docker proofs for T1–T6 + orphan-absent.
3. Separate PR to flip `MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED`.
4. Separate LIVE HTTPS / token approvals.
5. Preserve MD05/06/SIG overlays; no docker.sock; no full config mount.

Merge of this Draft does **not** authorize ops changes.
