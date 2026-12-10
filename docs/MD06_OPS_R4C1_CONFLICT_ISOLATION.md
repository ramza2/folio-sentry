# MD06-OPS-R4C1 — 충돌 격리 저장 후보 (CI only)

## Incident and decision

R3: scheduled reference collection reported STORE/PRICE_CONFLICT.
R4A: separately approved single GET, cached token only, read-only DB comparison.
60 received rows: 56 identical, one CLOSE discrepancy, three absent from DB.
Reproduced conflict, no price mutations, no token issuance. No historical
price correctness or provider correction claim; earlier failures not proven
to have the same cause. No price values or owner portfolio data in this report.

## Candidate contract

- `insert_md06_conflict_candidate` is a separate explicitly opted-in
  PostgreSQL CI candidate. Requires dedicated env guard plus actual
  loopback folio_ci connection URL and database/current/session user.
  No production collector, wrapper, scheduler, API or frontend caller.
- Full reference batch validation before price DML. Existing PARTIAL,
  RAW, KIS, 1d quality rules remain. Candidate refreshes/locks instrument
  and existing row. INSERT ON CONFLICT DO NOTHING; identical existing
  rows remain NOOP, retain first receipt. Only OHLCV discrepancies on a
  valid existing reference row yield conflict metadata (date and fixed
  field labels). Missing conflicting row, bad metadata, identity mismatch,
  invalid input or DB error remain fatal with batch savepoint rollback.
- No UPDATE, DELETE, commit, data correction, finality promotion or
  price values in conflict result. Returned counts and immutable conflict
  tuple describe staged writes, not proof of outer transaction commit.
  Status COMPLETE_WITH_CONFLICTS is a candidate result only; it is not
  yet a new scheduler status. Strict MD03 and MD06/MD08 reference entry
  points retain their original all-or-nothing conflict behavior.
- CI executes the additional synthetic cases in existing MD03 isolated
  PostgreSQL script: default-off and isolated guard, strict rollback,
  invalid-batch denial, CLOSE mismatch between new rows, exact replay,
  no-conflict status, multiple/volume-only conflict, original values
  and finality unchanged, outer rollback. Existing CI routing selects
  backend and auth-db-migration. CI must report
  FOLIOSENTRY_MD06_R4C1_CONFLICT_ISOLATION_POSTGRES_PASS.

## Remaining gates

The in-memory candidate conflict record is NOT durable evidence and does
not make historical data safe for analysis. Do not enable live collection
using this candidate. R4C2 must implement transactional durable conflict
records, idempotency and explicit resolution policy before activation;
R4C3 must prevent unresolved conflict rows from producing actionable
analysis and expose review status to the authenticated owner. Scheduler
result contract, cumulative counts, last-run evidence and mixed fatal
errors require compatible integration tests. Production schema changes,
deployment, actual data correction, and any further live KIS request
require their separate approval. No production migration or service
change in this PR; MD08 remains blocked. R4A diagnostic marker retained.
