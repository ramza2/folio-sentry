"""MD08C3 isolated PostgreSQL: pilot instrument resolve + session_factory path.

Runs ONLY on dedicated GitHub Actions folio_ci loopback database. No KIS, no
real assets, no production MiniPC DB. Proves DB resolver binds only
005930/XKRX/KRW and AAPL/XNAS/USD when tracked+active.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from uuid import uuid4

from sqlalchemy.orm import Session

from app.database import get_engine
from app.md08_instrument_resolve import (
    make_session_factory_resolver,
    resolve_bound_pilot_from_session,
)
from app.md08_long_history_collector import PILOT_DB_IDENTITIES, CollectorError
from app.md08_progress_store import instrument_key
from app.portfolio_models import Instrument, TrackedInstrument

if not (
    os.environ.get("FOLIOSENTRY_MD08C3_ISOLATED_DB_TEST") == "yes"
    and os.environ.get("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
    and os.environ.get("FOLIOSENTRY_DB_NAME") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_USER") == "folio_ci"
):
    raise SystemExit("MD08C3_ISOLATED_CI_GUARD_REQUIRED")

KR_KEY = instrument_key("KR", "005930")
US_KEY = instrument_key("US", "AAPL")
NOW = datetime.now(timezone.utc)


def main() -> None:
    engine = get_engine()
    with Session(engine) as session:
        with session.begin():
            # Clean prior synthetic rows if any (isolated CI DB).
            session.query(TrackedInstrument).delete()
            session.query(Instrument).filter(
                Instrument.normalized_symbol.in_(("005930", "AAPL", "880099"))
            ).delete(synchronize_session=False)

            kr = Instrument(
                id=uuid4(), market="KR", exchange_mic="XKRX", symbol="005930",
                normalized_symbol="005930", name="Samsung-CI", currency="KRW",
                asset_type="STOCK", timezone="Asia/Seoul", active=True,
            )
            us = Instrument(
                id=uuid4(), market="US", exchange_mic="XNAS", symbol="AAPL",
                normalized_symbol="AAPL", name="Apple-CI", currency="USD",
                asset_type="STOCK", timezone="America/New_York", active=True,
            )
            other = Instrument(
                id=uuid4(), market="KR", exchange_mic="XKRX", symbol="880099",
                normalized_symbol="880099", name="Other-CI", currency="KRW",
                asset_type="STOCK", timezone="Asia/Seoul", active=True,
            )
            session.add_all([kr, us, other])
            session.flush()
            session.add(TrackedInstrument(id=uuid4(), instrument_id=kr.id, kind="WATCH"))
            session.add(TrackedInstrument(id=uuid4(), instrument_id=us.id, kind="WATCH"))
            session.add(TrackedInstrument(id=uuid4(), instrument_id=other.id, kind="WATCH"))

        with session.begin():
            bound_kr = resolve_bound_pilot_from_session(session, KR_KEY)
            bound_us = resolve_bound_pilot_from_session(session, US_KEY)
            assert bound_kr.identity == PILOT_DB_IDENTITIES[KR_KEY]
            assert bound_us.identity == PILOT_DB_IDENTITIES[US_KEY]
            try:
                resolve_bound_pilot_from_session(session, "KR:880099")
                raise SystemExit("MD08C3_NON_PILOT_ACCEPTED")
            except CollectorError as exc:
                if str(exc) != "MD08_C3_INSTRUMENT_OUTSIDE_PILOT":
                    raise

    resolver = make_session_factory_resolver(lambda: Session(engine))
    assert resolver(KR_KEY).key == KR_KEY
    assert resolver(US_KEY).key == US_KEY
    print("FOLIOSENTRY_MD08C3_ISOLATED_RESOLVE_PASS")


if __name__ == "__main__":
    main()
