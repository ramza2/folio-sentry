# MD08D — Owner long-history management UI (default OFF)

Status: **Draft owner management UI** (final-close hardened). Reuses
MD08B/C1/C2/C3 planner, progress store validators, and runtime gates. Does
**not** unlock live KIS HTTPS. `MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False`
remains hard-blocked.

Base: `main@8fdcc2c460588d9b4efd08b56d3e21697b896889` (MD08C3 PR **#58**).
Draft PR **#59**.

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`,
`docs/MD08B1_LONG_HISTORY_PLANNER.md`, `docs/MD08C1_EXECUTION_SAFETY.md`,
`docs/MD08C2_COLLECTOR_PERSISTENCE.md`, `docs/MD08C3_COLLECTOR_RUNTIME.md`.

---

## Scope

| Included | Excluded / blocked |
|----------|--------------------|
| Owner-only capability / plan preview / status GET | Live KIS / new token |
| Korean management panel on 실제 종목 관리 | DB migration / ops timer changes |
| Command UI prepared; buttons **disabled** + handler blocked when `execution_allowed=false` | Actual durable mutate / collect until activation |
| Pilot fixed `PILOT_1Y_005930_AAPL` | 3Y/5Y or extra instruments |
| Server-side execution block (not UI-disable alone) | Trade signals / alerts |
| Read-only status snapshot (no mkdir / lock create / state rewrite) | Changing C1/C2/C3 write/lock contracts |
| Default-off `FOLIOSENTRY_MD08_OWNER_MANAGEMENT_ENABLED` | Main merge / deploy / MiniPC enablement |

---

## API contract

Prefix `/api/v1`. Global owner session + CSRF/Origin on POST. All `/api/`
responses `Cache-Control: no-store`.

### Capability (always safe GET)

`GET /market-data/long-history-capabilities`

Returns booleans + fixed pilot metadata. `execution_allowed` is always
`false` while live HTTPS runtime stays inactive. `block_reason` /
`block_reason_ko` explain why collection cannot start.

### Plan preview (GET, no durable write)

`GET /market-data/long-history-plan?approval_id=…&target_end=YYYY-MM-DD`

Reuses `preview_pilot_plan`. Response includes per-instrument `window_count`,
`estimated_request_count` (1 GET/window planning estimate), and
`total_estimated_request_count` (often ~8 for 1Y×2). Fields
`estimated_requests_are_planning_only=true` and Korean note clarify this is
**not** coverage proof. `durable_job_created=false`.

### Status (GET, read-only snapshot)

`GET /market-data/long-history-status`

Uses `read_state_snapshot_readonly()`:

- Never mkdir, never create `md08-state.lock`, never rewrite state.
- Opens lock/state with `O_RDONLY|O_NOFOLLOW(|O_NONBLOCK)`; validates type /
  owner / mode / size via **`fstat` on the open FD** (not a second path lookup).
- Reuses `_state_from_dict` after JSON decode (same schema invariants).
- Optional shared flock on an **existing** lock FD only (`LOCK_SH|LOCK_NB`).
- Writer contracts on `Md08ProgressStore` are unchanged.

Success:

- `progress_availability=NO_JOB` + `has_job=false` only when the private dir
  is valid and no state file exists.
- `progress_availability=READY` + job/instrument fields when a validated
  snapshot exists (progress ratio, inserted/unchanged, Korean labels,
  coverage unverified). `processing_complete` ≠ coverage verified.

Errors (**not** disguised as empty job; never hide symlink/FIFO/permission as
`NO_JOB`; never block forever on FIFO):

| Code | Meaning |
|------|---------|
| `MD08D_PROGRESS_PATH_UNCONFIGURED` | empty configured path |
| `MD08D_PROGRESS_PATH_MISSING` | directory absent |
| `MD08D_PROGRESS_PERMISSION` | unsafe ownership/mode, dangling symlink, FIFO/non-regular |
| `MD08D_PROGRESS_CORRUPT` | JSON/schema validation failed / oversized payload |
| `MD08D_PROGRESS_LOCK_BUSY` | exclusive writer holds lock (recoverable on retry) |
| `MD08D_PROGRESS_READ_FAILED` | other read failure |

### Commands (POST + CSRF)

`POST /market-data/long-history/commands`

Body requires `confirm_owner_command=true`, explicit `approval_id`, and for
start/pause/resume/recover/cancel the current `job_id` (plus
`instrument_key`/`attempt_id` for resume/recover). Stale job/attempt → 409.
Progress path errors use the same discrimination as status GET.
**After validation, every command returns 503
`MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED`** until a separate activation PR
flips the runtime constant. No HTTP `collect-window`. No second KIS path.

Env flag (UI only): `FOLIOSENTRY_MD08_OWNER_MANAGEMENT_ENABLED=yes`
(`compose.md08d.yml`, default `no`). Collector/ops flags stay in
`compose.md08.yml` and remain independent.

---

## Frontend

- `LongHistoryManagementPanel` on `RealPortfolioPage` (capability gated).
- When `execution_allowed=false`: all six mutation buttons `disabled` and
  click handlers refuse to POST (`canRunOwnerCommands` / `postLongHistoryCommand`).
- Capability failure and status failure are **separate**: capability error
  shows retry (“다시 확인”); status error shows “진행 상태 다시 확인” while
  plan preview remains usable when capability is OK.
- Transient `LOCK_BUSY` is recoverable via status retry — not shown as empty job.
- Plan preview invalidated (abort + clear) when approval ID / target end changes.
- Abort + monotonic request id + mount guard against races / stale results.
- Strict parsers: exactly two pilot keys, identity, duplicates, date range,
  non-negative integer counts, `next_window_index === windows_done`, valid
  state enum, `processing_complete` ↔ `PROCESSING_COMPLETE` consistency,
  empty/terminal consistency.
- Korean copy for window / inserted / unchanged / pause reasons; ~8 GET is a
  planning estimate only.

---

## Tests

- Backend: `backend/tests/test_md08d_owner_api.py` — default-off, 401, plan
  no-mutation, empty/job status, path/permission/corrupt/lock-busy
  discrimination, dangling symlink / FIFO / symlink-lock rejection,
  lock-busy→recover, plan independent of status failure, readonly no lock
  create, all commands blocked, stale job/attempt, CSRF, no KIS.
- Frontend: `frontend/src/longHistoryManagement.test.mjs` — parsers,
  coverage vs completion, race guard, execution helper, empty/terminal /
  `next_window_index` / state enum / `processing_complete` invariants.
- Preserve MD05/MD06/SIG01–03/MD08 offline suites (regression).

---

## Forbidden in this PR

Live KIS/token, MiniPC ops/DB/migration, service/timer changes, deploy,
main merge, flipping `MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED`, trade/alert
enablement, chart range expansion beyond MD07 90d, changing C1/C2/C3
exclusive write/lock semantics.
