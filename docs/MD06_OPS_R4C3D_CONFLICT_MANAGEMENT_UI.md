# MD06-OPS-R4C3-D — owner conflict management UI

Base a6a9658f (PR #84/main CI #499 SUCCESS). Frontend-only functionality;
no Backend contract, live capability, schema, production settings or dependencies changed.

## UI and contract
- Existing RealPortfolioPage entry opens a focused conflict management panel.
  A selected pending chart date opens the same panel with instrument/date
  filters and PENDING state. Panel can be closed without a write.
- Capability GET first; disabled/missing/invalid capability prevents list and
  mutations. Disabled is not a count of zero. Only when review enabled, fetch
  summary and page. Summary counts cover instrument/date across all states;
  list is separately paged and state-filtered. They are separate snapshots.
  Page size 20, offset <=10000, explicit refresh; no background polling.
  Registered catalog options plus instruments found on current page (historical
  untracked instruments can appear in all-instruments history).
- Fresh detail GET for selected conflict; exact old/incoming/current OHLCV
  decimal strings, mismatch fields, receipt times, baseline status, immutable
  decision/approval/evidence digest. No Number conversion of prices. Strict
  shape, identity, dates, chronological microsecond timestamps, row membership,
  duplicate/order/count and reference-only guard. No fabricated/demo data.
- Both server capability booleans (resolution_allowed and
  live_resolution_activated), review enabled, pending eligible row and
  explicit user confirmations are required for any write. Current backend
  advertises false, so approval fields/buttons remain disabled. No backend
  change or bypass to simulate permission.
- Prepared two-step flow for future authorized backend: choose keep or correct,
  evidence (not credentials), explicit review -> server approval UUID; compare
  server digest to local SHA256 of exact UTF-8 text, check snapshot/decision/
  identity and fixed 300s TTL. Clear raw input upon receipt. Explicit second
  confirmation -> only approval_id and confirm_resolution sent. Deadline
  uses monotonic performance.now() from request start, conservatively counting
  transit time; check at dispatch. Synchronous single-flight lock and local
  consumption, no retry on errors/uncertain outcome. Reload to reconcile.
  Changing selection/filter/page, refreshing or closing discards local
  approval (server expiration still applies). No localStorage, query string
  evidence, arbitrary prices, KIS, signal or alert dispatch.
- Validate success receipt and refresh list/summary; chart remount invalidates
  prior chart/analysis data. Existing reference chart remains separate.
  Existing visual design, accessible labels, responsive count cards, local
  horizontal scroll for exact-value comparison table. Browser acceptance
  (desktop/mobile and actual disabled controls) remains unverified.
- Current API pending approval registry remains process-local and evidence
  source accuracy is not independently verified. Raw evidence is not retained
  by server; no claim of external evidence verification. Read capability
  default OFF, runtime activation blocked. No live POST or operating data change.

## Tests
Node tests: capability contradiction/hold, exact prices and identity, date
and microsecond checks, pending/resolved audit, summary/page filters,
approval/receipt/expiry binding, GET/POST methods and CSRF, blocked mutation
(no fetch), static errors and no retry. Successful mutation tested only
against mocked future-capability responses; real PostgreSQL HTTP proof is
the existing R4C3-B isolated CI, not a browser/operating activation.
Existing frontend test, typecheck/build and CI gate required.
No new browser runner, backend dependencies, database migration, server
temporary files or backups. R4C3-E must resolve release admission and
integrated acceptance before any separately approved production deployment.
