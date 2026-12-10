"""Last CI step: committed, multi-connection PostgreSQL MD06 candidate tests.

Uses ONLY the ephemeral folio_ci service. Committed synthetic audit rows are
immutable by design; never disable triggers to delete them. The CI service
is destroyed at job completion. No production DB, KIS or scheduler I/O.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from threading import Barrier
from uuid import uuid4

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from app.database import get_engine
from app.market_data import InstrumentIdentity, normalize_kis_daily_response
from app.md06_daily_collector import load_targets, store_batch
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_models import PriceBar
from app.price_conflict_models import PRICE_CONFLICT as C, PRICE_RESOLUTION as R
from app.price_conflict_repository import FLAG, resolve_conflict, require
from app.price_repository import insert_reference_daily_batch

if not (os.getenv(FLAG) == "yes"
        and os.getenv("FOLIOSENTRY_MD06_R4C3A_CONCURRENT_CI_TEST") == "yes"
        and os.getenv("GITHUB_ACTIONS") == "true"
        and os.getenv("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
        and os.getenv("FOLIOSENTRY_DB_NAME") == "folio_ci"
        and os.getenv("FOLIOSENTRY_DB_USER") == "folio_ci"):
    raise SystemExit("MD06_R4C3A_ISOLATED_CONCURRENCY_GUARD_REQUIRED")

base_engine = get_engine()
url = base_engine.url
assert (url.get_backend_name(), url.host, url.database, url.username) == (
    "postgresql", "127.0.0.1", "folio_ci", "folio_ci")
engine = create_engine(url, pool_pre_ping=True, connect_args={
    "connect_timeout": 2, "options": "-c statement_timeout=10000 -c lock_timeout=8000",
})
identity = InstrumentIdentity("KR", "XKRX", "880028", "KRW")
first = datetime(2026, 11, 24, 0, tzinfo=timezone.utc)
now = first + timedelta(minutes=1)
sample = dict(stck_oprc="100", stck_hgpr="110", stck_lwpr="90",
              stck_clpr="105", acml_vol="123")
batch = normalize_kis_daily_response(
    {"rt_cd": "0", "output2": [
        dict(sample, stck_bsop_date="20261120"),
        dict(sample, stck_bsop_date="20261123"),
    ]}, identity=identity, price_basis="RAW", fetched_at=first,
)
new, baseline = batch.bars
incoming = replace(batch, bars=(
    replace(new, fetched_at=now),
    replace(baseline, close=Decimal("106"), fetched_at=now),
))

def race(worker):
    barrier = Barrier(2)
    def run():
        barrier.wait(timeout=5)
        return worker()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        return [f.result(timeout=25) for f in futures]

try:
    with Session(engine) as db, db.begin():
        require(db, True)
        # Prior MD08C3 test intentionally retains other synthetic tracked
        # instruments in this disposable service. Never delete/reuse them.
        for table in (PriceBar, C, R):
            assert db.scalar(select(func.count()).select_from(table)) == 0
        assert db.scalar(select(func.count()).select_from(Instrument).where(
            Instrument.normalized_symbol == identity.symbol)) == 0
        prior_instruments = db.scalar(select(func.count()).select_from(Instrument))
        prior_tracked = db.scalar(select(func.count()).select_from(TrackedInstrument))
        inst = Instrument(market="KR", exchange_mic="XKRX", symbol=identity.symbol,
                          normalized_symbol=identity.symbol, name="CI synthetic only",
                          currency="KRW", asset_type="STOCK", timezone="Asia/Seoul")
        db.add(inst)
        db.flush()
        iid = inst.id
        db.add(TrackedInstrument(instrument_id=iid, kind="WATCH"))
        db.flush()
        insert_reference_daily_batch(
            db, iid, replace(batch, bars=(baseline,)), now=first, allow_write=True)
    targets = load_targets(engine, "KR", conflict_mode=True)
    matches = tuple(t for t in targets if t.instrument_id == iid)
    assert len(matches) == 1 and matches[0].identity == identity
    target = matches[0]
    assert load_targets(engine, "KR") == targets

    # Two connections compete for exactly the same mixed batch; both use the
    # actual collector storage adapter with its own commit boundary.
    results = race(lambda: store_batch(engine, target, incoming, now,
                                       conflict_mode=True))
    assert sorted((r.storage.inserted, r.storage.unchanged,
                   r.created_conflicts, r.existing_conflicts) for r in results) == [
        (0, 1, 0, 1), (1, 0, 1, 0)]
    assert all(r.storage.status == "COMPLETE_WITH_CONFLICTS" for r in results)
    cid = results[0].conflict_ids[0]
    assert results[1].conflict_ids == (cid,)
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(C)) == 1
        assert db.scalar(select(func.count()).select_from(PriceBar)) == 2
        assert db.scalar(select(PriceBar.close).where(
            PriceBar.instrument_id == iid, PriceBar.session_date == baseline.session_date)) == 105
    print("FOLIOSENTRY_MD06_R4C3A_CONCURRENT_COLLECTOR_LEDGER_PASS")

    # Same explicit synthetic approval on two separate connections: exactly
    # one committed correction and one idempotent replay, never two audits.
    approval = uuid4()
    def correct():
        with Session(engine) as db, db.begin():
            return resolve_conflict(
                db, cid, approval_id=approval, decision="CORRECTED",
                evidence_sha256="a" * 64, now=now + timedelta(minutes=1),
                allow_write=True, confirm_resolution=True)
    assert sorted(race(correct)) == ["ALREADY_RESOLVED", "CORRECTED"]
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(R)) == 1
        assert db.scalar(select(func.count()).select_from(C)) == 1
        row = db.scalars(select(PriceBar).where(
            PriceBar.instrument_id == iid, PriceBar.session_date == baseline.session_date)).one()
        assert row.close == 106 and row.fetched_at == now
        assert row.quality_status == "PARTIAL" and not row.is_final and row.source_observed_at is None
        assert db.execute(select(C.c.old_close, C.c.incoming_close)).one() == (105, 106)
        assert db.scalar(select(func.count()).select_from(Instrument)) == prior_instruments + 1
        assert db.scalar(select(func.count()).select_from(TrackedInstrument)) == prior_tracked + 1
    print("FOLIOSENTRY_MD06_R4C3A_CONCURRENT_RESOLUTION_PASS")
    print("R4C3A_SYNTHETIC_COMMITTED_ROWS_RETAINED_ONLY_UNTIL_CI_SERVICE_TEARDOWN")
finally:
    engine.dispose()
    base_engine.dispose()
