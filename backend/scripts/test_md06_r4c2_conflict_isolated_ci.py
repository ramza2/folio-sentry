"""R4C2 real PostgreSQL, synthetic data only, rollback. No KIS I/O."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from uuid import uuid4

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.database import get_engine
from app.market_data import InstrumentIdentity, normalize_kis_daily_response
from app.portfolio_models import Instrument
from app.price_models import PriceBar
from app.price_repository import PriceBarStorageError, insert_reference_daily_batch
from app.price_conflict_models import PRICE_CONFLICT as C, PRICE_RESOLUTION as R
from app.price_conflict_repository import store_conflict_batch, resolve_conflict, FLAG

if not (
    os.getenv(FLAG) == "yes"
    and os.getenv("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
    and os.getenv("FOLIOSENTRY_DB_NAME") == "folio_ci"
    and os.getenv("FOLIOSENTRY_DB_USER") == "folio_ci"
):
    raise SystemExit("MD06_R4C2_ISOLATED_CI_GUARD_REQUIRED")

identity = InstrumentIdentity("KR", "XKRX", "000008", "KRW")
first = datetime(2026, 11, 24, 0, tzinfo=timezone.utc)
now = first + timedelta(hours=1)
sample = dict(stck_oprc="100", stck_hgpr="110", stck_lwpr="90",
              stck_clpr="105", acml_vol="123")
batch = normalize_kis_daily_response(
    {"rt_cd": "0", "output2": [
        dict(sample, stck_bsop_date=d)
        for d in ("20261119", "20261120", "20261123")
    ]}, identity=identity, price_basis="RAW", fetched_at=first,
)
left, middle, right = batch.bars
old = replace(batch, bars=(middle,))
incoming = replace(batch, bars=(
    replace(left, fetched_at=now),
    replace(middle, close=Decimal("106"), fetched_at=now),
    replace(right, fetched_at=now),
))
digest = "a" * 64

def denied(call, code):
    try:
        call()
    except PriceBarStorageError as exc:
        assert str(exc) == code
    else:
        raise AssertionError("EXPECTED_DENIAL")

with Session(get_engine()) as db:
    try:
        assert tuple(db.execute(text(
            "SELECT current_database(), current_user, session_user"
        )).one()) == ("folio_ci", "folio_ci", "folio_ci")
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "20261210_conflict01"
        for table in (C, R):
            assert db.scalar(select(func.count()).select_from(table)) == 0
        inst = Instrument(market="KR", exchange_mic="XKRX", symbol=identity.symbol,
                          normalized_symbol=identity.symbol, name="CI synthetic only",
                          currency="KRW", asset_type="STOCK", timezone="Asia/Seoul")
        db.add(inst)
        db.flush()
        insert_reference_daily_batch(db, inst.id, old, now=first, allow_write=True)
        original = db.scalars(select(PriceBar)).one()
        bar_id = original.id

        def stored():
            return db.get(PriceBar, bar_id, populate_existing=True)

        def counts():
            return tuple(db.scalar(select(func.count()).select_from(table))
                         for table in (PriceBar, C, R))

        def ingest(b=incoming, clock=now):
            return store_conflict_batch(db, inst.id, b, now=clock, allow_write=True)

        def resolve(cid, approval, decision="CORRECTED", **kw):
            args = dict(approval_id=approval, decision=decision,
                        evidence_sha256=digest, now=now + timedelta(minutes=1),
                        allow_write=True, confirm_resolution=True)
            args.update(kw)
            return resolve_conflict(db, cid, **args)

        denied(lambda: store_conflict_batch(db, inst.id, incoming, now=now),
               "PRICE_CONFLICT_WRITE_DISABLED")
        os.environ.pop(FLAG)
        try:
            denied(ingest, "MD06_R4C1_ISOLATED_ONLY")
        finally:
            os.environ[FLAG] = "yes"
        assert counts() == (1, 0, 0)
        # Earlier new row is staged before receipt-order failure on the
        # conflicting row. The enclosing savepoint must undo both.
        late_failure = replace(incoming, bars=(
            incoming.bars[0],
            replace(incoming.bars[1], fetched_at=first - timedelta(seconds=1)),
        ))
        denied(lambda: ingest(late_failure), "PRICE_CONFLICT_RECEIPT_ORDER")
        assert counts() == (1, 0, 0)

        # Force the real ledger INSERT to fail after the earlier new price.
        # Savepoint rollback must leave neither price nor ledger residue.
        with db.begin_nested() as sp:
            db.execute(text(
                "ALTER TABLE price_bar_conflict "
                "ADD CONSTRAINT ci_r4c2_reject_intake CHECK (false)"
            ))
            try:
                ingest()
            except DBAPIError:
                pass
            else:
                raise AssertionError("LEDGER_INSERT_MUST_FAIL")
            assert counts() == (1, 0, 0)
            sp.rollback()

        result = ingest()
        cid = result.conflict_ids[0]
        assert (result.storage.inserted, result.storage.unchanged,
                result.storage.status, result.created_conflicts,
                result.existing_conflicts) == (2, 0, "COMPLETE_WITH_CONFLICTS", 1, 0)
        assert result.storage.conflicts[0].different_fields == ("CLOSE",)
        assert counts() == (3, 1, 0)
        assert stored().close == 105 and stored().fetched_at == first
        item = db.execute(select(C).where(C.c.id == cid)).mappings().one()
        assert (item["old_close"], item["incoming_close"]) == (105, 106)
        assert item["old_fetched_at"] == first and item["incoming_fetched_at"] == now

        later = now + timedelta(minutes=2)
        replay = ingest(replace(incoming, bars=tuple(
            replace(b, fetched_at=later) for b in incoming.bars)), later)
        assert (replay.storage.inserted, replay.storage.unchanged,
                replay.created_conflicts, replay.existing_conflicts,
                replay.conflict_ids) == (0, 2, 0, 1, (cid,))
        assert counts() == (3, 1, 0)

        approval = uuid4()
        denied(lambda: resolve(cid, approval, confirm_resolution=False),
               "PRICE_CONFLICT_APPROVAL_REQUIRED")
        denied(lambda: resolve(cid, approval, evidence_sha256="invalid"),
               "PRICE_CONFLICT_INPUT_INVALID")
        # A second candidate against the same baseline must be explicitly reviewed.
        alternate = replace(incoming, bars=(
            replace(incoming.bars[1], close=Decimal("107")),))
        other = ingest(alternate).conflict_ids[0]
        denied(lambda: resolve(cid, approval), "PRICE_CONFLICT_COMPETING_PENDING")
        assert counts() == (3, 2, 0)
        kept = uuid4()
        assert resolve(other, kept, "KEEP_EXISTING") == "KEEP_EXISTING"
        assert stored().close == 105
        denied(lambda: resolve(cid, kept), "PRICE_CONFLICT_APPROVAL_REUSED")

        # Stale baseline is denied even with an explicit confirmation.
        with db.begin_nested() as sp:
            db.execute(update(PriceBar).where(PriceBar.id == bar_id).values(close=108))
            denied(lambda: resolve(cid, approval), "PRICE_CONFLICT_STALE_BASELINE")
            sp.rollback()
        assert stored().close == 105 and counts() == (3, 2, 1)

        # A failed audit insert must roll back the staged price correction.
        # Reuse an approval id already belonging to the other resolution above
        # (early guard); additionally use a temporary check to force a DML error
        # after price update, then roll back the test-only DDL savepoint.
        with db.begin_nested() as sp:
            db.execute(text(
                "ALTER TABLE price_bar_conflict_resolution "
                "ADD CONSTRAINT ci_r4c2_reject_correction CHECK (decision <> 'CORRECTED')"
            ))
            try:
                resolve(cid, approval)
            except DBAPIError:
                pass
            else:
                raise AssertionError("AUDIT_INSERT_MUST_FAIL")
            assert stored().close == 105 and counts() == (3, 2, 1)
            sp.rollback()

        assert resolve(cid, approval) == "CORRECTED"
        assert resolve(cid, approval) == "ALREADY_RESOLVED"
        denied(lambda: resolve(cid, uuid4()), "PRICE_CONFLICT_ALREADY_RESOLVED")
        bar = stored()
        assert bar.close == 106 and bar.fetched_at == now
        assert bar.quality_status == "PARTIAL" and bar.is_final is False
        assert bar.source_observed_at is None
        assert counts() == (3, 2, 2)
        assert db.execute(select(C.c.old_close, C.c.incoming_close).where(
            C.c.id == cid)).one() == (105, 106)

        for table, key, val in ((C, C.c.id, cid), (R, R.c.conflict_id, cid)):
            for statement in (update(table).where(key == val).values(
                    {key.name: val}), delete(table).where(key == val)):
                try:
                    with db.begin_nested():
                        db.execute(statement)
                except DBAPIError:
                    pass
                else:
                    raise AssertionError("AUDIT_MUST_BE_APPEND_ONLY")
        # Truncation protection is tested on child to avoid FK-only rejection.
        try:
            with db.begin_nested():
                db.execute(text("TRUNCATE price_bar_conflict_resolution"))
        except DBAPIError:
            pass
        else:
            raise AssertionError("AUDIT_TRUNCATE_MUST_FAIL")
        assert counts() == (3, 2, 2)
        print("FOLIOSENTRY_MD06_R4C2_CONFLICT_LEDGER_RESOLUTION_PASS")
    finally:
        db.rollback()

with Session(get_engine()) as db:
    for table in (PriceBar, C, R):
        assert db.scalar(select(func.count()).select_from(table)) == 0
    assert db.scalar(select(func.count()).select_from(Instrument).where(
        Instrument.normalized_symbol == identity.symbol)) == 0
print("FOLIOSENTRY_MD06_R4C2_ISOLATED_ROLLBACK_PASS")
