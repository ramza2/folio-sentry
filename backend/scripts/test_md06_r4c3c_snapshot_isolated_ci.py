"""R4C3-C real PostgreSQL read-only snapshot proof (disposable CI only).

Interleave an independent committed writer between chart row load and
conflict lookup. The actual history API must see only one DB snapshot.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import select, text, func
from sqlalchemy.orm import Session

from app import md07_reference_history as history
from app.database import get_engine
from app.market_data import InstrumentIdentity, normalize_kis_daily_response
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_conflict_models import PRICE_CONFLICT as C, PRICE_RESOLUTION as R
from app.price_conflict_repository import FLAG, require, store_conflict_batch, resolve_conflict
from app.price_models import PriceBar
from app.price_repository import insert_reference_daily_batch

if not (os.getenv("GITHUB_ACTIONS") == "true"
        and os.getenv("FOLIOSENTRY_MD06_R4C3C_ISOLATED_READ_TEST") == "yes"
        and os.getenv(FLAG) == "yes"
        and os.getenv("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
        and os.getenv("FOLIOSENTRY_DB_NAME") == "folio_ci"
        and os.getenv("FOLIOSENTRY_DB_USER") == "folio_ci"):
    raise SystemExit("MD06_R4C3C_ISOLATED_GUARD_REQUIRED")

engine = get_engine()
identity = InstrumentIdentity("KR", "XKRX", "880036", "KRW")
first = datetime(2026, 11, 24, 0, tzinfo=timezone.utc)
incoming_at = first + timedelta(minutes=1)
now = first + timedelta(hours=1)
batch = normalize_kis_daily_response({"rt_cd": "0", "output2": [
    dict(stck_bsop_date="20261123", stck_oprc="100", stck_hgpr="110",
         stck_lwpr="90", stck_clpr="105", acml_vol="123")
]}, identity=identity, price_basis="RAW", fetched_at=first)
incoming = replace(batch, bars=(replace(batch.bars[0], close=Decimal("106"),
                                        fetched_at=incoming_at),))

class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return now if tz is None else now.astimezone(tz)

try:
    with Session(engine) as db, db.begin():
        require(db, True)
        assert db.scalar(select(func.count()).select_from(Instrument).where(
            Instrument.normalized_symbol == identity.symbol)) == 0
        inst = Instrument(market="KR", exchange_mic="XKRX", symbol=identity.symbol,
                          normalized_symbol=identity.symbol, name="CI synthetic only",
                          currency="KRW", asset_type="STOCK", timezone="Asia/Seoul")
        db.add(inst)
        db.flush()
        iid = inst.id
        tracked = TrackedInstrument(instrument_id=iid, kind="WATCH")
        db.add(tracked)
        db.flush()
        tid = tracked.id
        insert_reference_daily_batch(db, iid, batch, now=first, allow_write=True)

    original_review = history.review_selected
    created = []

    def assert_reader(db):
        assert db.execute(text("SHOW transaction_isolation")).scalar_one() == "repeatable read"
        assert db.execute(text("SHOW transaction_read_only")).scalar_one() == "on"
        return db.execute(text("SELECT pg_backend_pid()")).scalar_one()

    def insert_between(db, bars, *, ledger):
        reader_pid = assert_reader(db)
        assert ledger and len(bars) == 1
        with Session(engine) as writer, writer.begin():
            assert writer.execute(text("SELECT pg_backend_pid()")).scalar_one() != reader_pid
            result = store_conflict_batch(writer, iid, incoming, now=incoming_at, allow_write=True)
            assert result.created_conflicts == 1
            created.extend(result.conflict_ids)
        # Writer committed after the read snapshot was acquired.
        return original_review(db, bars, ledger=ledger)

    def resolve_between(db, bars, *, ledger):
        reader_pid = assert_reader(db)
        assert ledger and len(bars) == 1
        with Session(engine) as writer, writer.begin():
            assert writer.execute(text("SELECT pg_backend_pid()")).scalar_one() != reader_pid
            assert resolve_conflict(writer, created[0], approval_id=uuid4(), decision="CORRECTED",
                                    evidence_sha256="a"*64, now=now, allow_write=True,
                                    confirm_resolution=True) == "CORRECTED"
        return original_review(db, bars, ledger=ledger)

    flags = {
        "FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED": "yes",
        "FOLIOSENTRY_SIG01_REFERENCE_INDICATORS_ENABLED": "yes",
        "FOLIOSENTRY_SIG02_REFERENCE_ASSESSMENT_ENABLED": "yes",
        "FOLIOSENTRY_SIG03_REFERENCE_BACKTEST_ENABLED": "yes",
    }
    with patch.dict(os.environ, flags), patch.object(history, "datetime", FrozenDateTime):
        with patch.object(history, "review_selected", insert_between):
            before = history.reference_history(tid, 90)
        assert isinstance(before, dict)
        assert before["conflict_review_status"] == "NO_PENDING_CONFLICTS"
        assert Decimal(before["bars"][0]["close"]) == 105
        pending = history.reference_history(tid, 90)
        assert pending["conflict_review_status"] == "REVIEW_REQUIRED"
        assert pending["conflict_dates"] == [batch.bars[0].session_date]
        for fn in (history.reference_indicators, history.reference_assessment):
            assert fn(tid).status_code == 409
        assert history.reference_backtest(tid, include_evaluations=True).status_code == 409
        with patch.object(history, "review_selected", resolve_between):
            during = history.reference_history(tid, 90)
        assert during["conflict_review_status"] == "REVIEW_REQUIRED"
        assert Decimal(during["bars"][0]["close"]) == 105
        after = history.reference_history(tid, 90)
        assert after["conflict_review_status"] == "NO_PENDING_CONFLICTS"
        assert Decimal(after["bars"][0]["close"]) == 106
        assert after["conflict_dates"] == []
        assert isinstance(history.reference_indicators(tid), dict)
        assert isinstance(history.reference_assessment(tid), dict)
        assert isinstance(history.reference_backtest(tid, include_evaluations=True), dict)

    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(C).where(C.c.id == created[0])) == 1
        assert db.scalar(select(func.count()).select_from(R).where(R.c.conflict_id == created[0])) == 1
        bar = db.scalars(select(PriceBar).where(PriceBar.instrument_id == iid)).one()
        assert bar.close == 106 and bar.quality_status == "PARTIAL" and not bar.is_final

    print("FOLIOSENTRY_MD06_R4C3C_REPEATABLE_READ_CONFLICT_SNAPSHOT_PASS")
    print("FOLIOSENTRY_MD06_R4C3C_ANALYSIS_BLOCK_AND_RESOLUTION_PASS")
    print("R4C3C_SYNTHETIC_COMMITTED_ROWS_RETAINED_ONLY_UNTIL_CI_SERVICE_TEARDOWN")
finally:
    engine.dispose()
