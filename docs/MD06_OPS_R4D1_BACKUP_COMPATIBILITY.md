# MD06-OPS-R4D1 backup/restore schema compatibility

Read-only preflight on 2026-12-14: legacy production schema quality02,
daily backup checksum passed, restoration of latest archive not attempted.
Before deploying conflict01, the host scripts must accept that exact revision
and require all earlier schema tables, both new ledger tables and four enabled
append-only audit triggers. Otherwise the next daily backup would be refused.
Both backup and restore preflight now require these checks. Backup also checks
the archive TOC for both conflict ledger TABLE DATA entries; no raw data output.
Unknown revisions and incomplete audit guards still fail closed. The trigger
metadata check is not cryptographic attestation of the DB owner/function body.

Existing isolated CI covers the actual Alembic migration, real conflict data
and pg_dump/pg_restore (R4C3-E1/E2). Extend the standard backup shell E2E on its
disposable synthetic PostgreSQL: new revision without ledger denied, disabled
trigger denied at backup and at restore even with valid checksum, complete
revision daily backup and isolated restore pass. Preserve legacy revision
and retention cases. No additional Docker/browser rehearsal necessary for
these host-only scripts; no application, Compose or migration modifications.

Before actual migration, ensure the host scripts (including systemd's
WorkingDirectory and ExecStart target) use the approved new checkout.
Verify backup and collection wrapper compatibility, preserve rollback
images/pins and do not blindly revert the host scripts to quality02-only
versions after conflict01. R4D2 should build only the final approved SHA,
R4D3 should first reuse the recent verified archive and restore it into a
network-none disposable PostgreSQL, then decide whether a newer recovery
point is needed when the approved maintenance window begins. No production
backup, migration, deployment, restore, timer or credential change in this PR.
