# MD08D — Owner long-history management UI (default OFF)

Status: **Draft owner management UI**. Reuses MD08B/C1/C2/C3 planner,
progress store, and runtime gates. Does **not** unlock live KIS HTTPS.
`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` remains hard-blocked.

Base: `main@8fdcc2c460588d9b4efd08b56d3e21697b896889` (MD08C3 PR **#58** merge;
post-merge CI run **#434** SUCCESS).

Related: `docs/MD08A_LONG_HISTORY_ACQUISITION.md`,
`docs/MD08B1_LONG_HISTORY_PLANNER.md`, `docs/MD08C1_EXECUTION_SAFETY.md`,
`docs/MD08C2_COLLECTOR_PERSISTENCE.md`, `docs/MD08C3_COLLECTOR_RUNTIME.md`.

---

## Scope

| Included | Excluded / blocked |
|----------|--------------------|
| Owner-only capability / plan preview / status GET | Live KIS / new token |
| Korean management panel on 실제 종목 관리 | DB migration / ops timer changes |
| Command UI: plan-create · start · pause · resume · recover · cancel | Actual durable mutate / collect until activation |
| Pilot fixed `PILOT_1Y_005930_AAPL` | 3Y/5Y or extra instruments |
| Server-side execution block (not UI-disable alone) | Trade signals / alerts |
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
`estimated_request_count` (1 GET/window), and
`total_estimated_request_count`. `durable_job_created=false`.

### Status (GET, progress-file metadata only)

`GET /market-data/long-history-status`

Reads existing `Md08ProgressStore` when a private progress dir is present.
Shows job/instrument state, progress ratio, `inserted_count` /
`unchanged_count`, Korean state labels, and **coverage unverified** flags.
`processing_complete` ≠ coverage verified.

### Commands (POST + CSRF)

`POST /market-data/long-history/commands`

Body requires `confirm_owner_command=true`, explicit `approval_id`, and for
start/pause/resume/recover/cancel the current `job_id` (plus
`instrument_key`/`attempt_id` for resume/recover). Stale job/attempt → 409.
**After validation, every command returns 503
`MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED`** until a separate activation PR
flips the runtime constant. No HTTP `collect-window`. No second KIS path.

Env flag (UI only): `FOLIOSENTRY_MD08_OWNER_MANAGEMENT_ENABLED=yes`
(`compose.md08d.yml`, default `no`). Collector/ops flags stay in
`compose.md08.yml` and remain independent.

---

## Frontend

- `LongHistoryManagementPanel` on `RealPortfolioPage` (capability gated).
- Plan preview form; progress with inserted/unchanged and coverage copy.
- Command buttons prepared but server-refused; Korean block reason shown.
- Abort + monotonic request id race guard (`shouldApplyLongHistoryResult`).
- Strict parsers in `longHistoryManagement.ts`; no DEMO fallback, no localStorage secrets.

---

## Tests

- Backend: `backend/tests/test_md08d_owner_api.py` — default-off, 401, plan
  preview no-mutation, empty/job status, all commands blocked, stale
  job/attempt, CSRF, no KIS touch.
- Frontend: `frontend/src/longHistoryManagement.test.mjs` — parsers, coverage
  vs completion, race guard.
- Preserve MD05/MD06/SIG01–03/MD08 offline suites (regression).

---

## Forbidden in this PR

Live KIS/token, MiniPC ops/DB/migration, service/timer changes, deploy,
main merge, flipping `MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED`, trade/alert
enablement, chart range expansion beyond MD07 90d.
