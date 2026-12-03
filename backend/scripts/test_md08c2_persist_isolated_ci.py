"""MD08C2 isolated PostgreSQL persistence / concurrency checks.

Runs ONLY on dedicated GitHub Actions folio_ci loopback database (same guard
pattern as MD08B2 / MD03). No KIS, no real assets, no production MiniPC DB.

Proves:
1. Fresh INSERT of RAW/PARTIAL reference bars
2. Identical re-insert → unchanged NOOP
3. Mid-batch conflict rolls back the whole savepoint/txn (no partial rows)
4. Concurrent INSERT of distinct sessions does not corrupt uniqueness
5. Commit-before-progress fault → same-window idempotent replay (unchanged)

FakeStore unit tests must NOT be cited as this PASS.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
import os
import threading

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.database import get_engine
from app.market_data import InstrumentIdentity, normalize_kis_daily_response
from app.md08_long_history_collector import (
    BoundPilotInstrument,
    revalidate_instrument_row,
)
from app.md08_progress_store import instrument_key
from app.portfolio_models import Instrument
from app.price_models import PriceBar
from app.price_repository import (
    PriceBarStorageError,
    insert_reference_daily_batch,
)

if not (
    os.environ.get("FOLIOSENTRY_MD08C2_ISOLATED_DB_TEST") == "yes"
    and os.environ.get("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
    and os.environ.get("FOLIOSENTRY_DB_NAME") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_USER") == "folio_ci"
):
    raise SystemExit("MD08C2_ISOLATED_CI_GUARD_REQUIRED")

FETCHED = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)
DAY = date(2026, 11, 19)
DAY2 = date(2026, 11, 18)
# Valid KR 6-digit pads (market_data contract); avoid MD08B2 880001–880003.
SYM_A = "880010"
SYM_B = "880011"

# Proven MD03 folio_ci OHLC band: high>=max(open,close), low<=min(open,close).
_OHLC = {
    "stck_oprc": "100",
    "stck_hgpr": "110",
    "stck_lwpr": "90",
    "stck_clpr": "105",
    "acml_vol": "123456",
}


def _batch(symbol: str, days: list[date], *, close: str | None = None):
    identity = InstrumentIdentity("KR", "XKRX", symbol, "KRW")
    clpr = close if close is not None else _OHLC["stck_clpr"]
    rows = [
        {
            "stck_bsop_date": d.strftime("%Y%m%d"),
            **_OHLC,
            "stck_clpr": clpr,
        }
        for d in days
    ]
    return normalize_kis_daily_response(
        {"rt_cd": "0", "output2": rows},
        identity=identity, price_basis="RAW", fetched_at=FETCHED,
    )


engine = get_engine()
assert engine.dialect.name == "postgresql"

# Cleanup prior synthetic rows for this script's symbols.
with Session(engine) as db, db.begin():
    db.execute(text(
        "DELETE FROM price_bar WHERE instrument_id IN "
        "(SELECT id FROM instrument WHERE normalized_symbol IN "
        f"('{SYM_A}', '{SYM_B}'))"
    ))
    db.execute(text(
        "DELETE FROM instrument WHERE normalized_symbol IN "
        f"('{SYM_A}', '{SYM_B}')"
    ))

instrument_id = None
with Session(engine) as db, db.begin():
    inst = Instrument(
        market="KR", exchange_mic="XKRX", symbol=SYM_A,
        normalized_symbol=SYM_A, name="MD08C2 synthetic A",
        currency="KRW", asset_type="STOCK", timezone="Asia/Seoul",
    )
    db.add(inst)
    db.flush()
    instrument_id = inst.id
    bound = BoundPilotInstrument(
        key=instrument_key("KR", SYM_A),
        instrument_id=instrument_id,
        identity=InstrumentIdentity("KR", "XKRX", SYM_A, "KRW"),
    )
    revalidate_instrument_row(db, bound, for_update=True)

    batch = _batch(SYM_A, [DAY])
    first = insert_reference_daily_batch(
        db, instrument_id, batch, now=FETCHED, allow_write=True,
    )
    assert (first.inserted, first.unchanged) == (1, 0)
    again = insert_reference_daily_batch(
        db, instrument_id, batch, now=FETCHED, allow_write=True,
    )
    assert (again.inserted, again.unchanged) == (0, 1)
    row = db.scalars(select(PriceBar).where(PriceBar.instrument_id == instrument_id)).one()
    assert row.quality_status == "PARTIAL" and row.is_final is False
    assert row.source_observed_at is None and row.price_basis == "RAW"
    day2_only = _batch(SYM_A, [DAY2])
    assert insert_reference_daily_batch(
        db, instrument_id, day2_only, now=FETCHED, allow_write=True,
    ).inserted == 1

assert instrument_id is not None

# Conflict: OHLC-valid bars that diverge only on close (MD03 pattern).
# Batch = DAY2 unchanged + DAY close+1 → repository conflict; nested
# savepoint must not leave partial rows or wipe priors.
with Session(engine) as db, db.begin():
    two = _batch(SYM_A, [DAY2, DAY])
    day_bar = two.bars[1]
    conflict_batch = replace(two, bars=(
        two.bars[0],
        replace(day_bar, close=day_bar.close + 1),
    ))
    count_before = db.scalars(
        select(func.count()).select_from(PriceBar).where(
            PriceBar.instrument_id == instrument_id,
        )
    ).one()
    try:
        with db.begin_nested():
            insert_reference_daily_batch(
                db, instrument_id, conflict_batch, now=FETCHED, allow_write=True,
            )
    except PriceBarStorageError as exc:
        assert str(exc) == "PRICE_BAR_CONFLICT_NEEDS_REVIEW"
    else:
        raise AssertionError("conflict must fail closed")
    count_after = db.scalars(
        select(func.count()).select_from(PriceBar).where(
            PriceBar.instrument_id == instrument_id,
        )
    ).one()
    assert count_after == count_before

print("FOLIOSENTRY_MD08C2_INSERT_UNCHANGED_CONFLICT_PASS")

# Concurrent distinct-session inserts.
barrier = threading.Barrier(2)
errors: list[str] = []


def _writer(symbol: str, day: date) -> None:
    try:
        with Session(engine) as db, db.begin():
            inst = db.scalars(
                select(Instrument).where(Instrument.normalized_symbol == symbol)
            ).one_or_none()
            if inst is None:
                inst = Instrument(
                    market="KR", exchange_mic="XKRX", symbol=symbol,
                    normalized_symbol=symbol, name=f"MD08C2 {symbol}",
                    currency="KRW", asset_type="STOCK", timezone="Asia/Seoul",
                )
                db.add(inst)
                db.flush()
            barrier.wait(timeout=10)
            batch = _batch(symbol, [day])
            insert_reference_daily_batch(
                db, inst.id, batch, now=FETCHED, allow_write=True,
            )
    except Exception as exc:  # noqa: BLE001
        errors.append(str(exc))


# Ensure SYM_B exists path and SYM_A uses a fresh day.
DAY3 = date(2026, 11, 17)
t1 = threading.Thread(target=_writer, args=(SYM_A, DAY3))
t2 = threading.Thread(target=_writer, args=(SYM_B, DAY3))
t1.start()
t2.start()
t1.join(15)
t2.join(15)
assert not errors, errors
with Session(engine) as db:
    a = db.scalars(select(func.count()).select_from(PriceBar).join(Instrument).where(
        Instrument.normalized_symbol == SYM_A, PriceBar.session_date == DAY3,
    )).one()
    b = db.scalars(select(func.count()).select_from(PriceBar).join(Instrument).where(
        Instrument.normalized_symbol == SYM_B, PriceBar.session_date == DAY3,
    )).one()
    assert a == 1 and b == 1

print("FOLIOSENTRY_MD08C2_CONCURRENT_INSERT_PASS")

# Idempotent replay after "commit then progress-save failure": re-insert unchanged.
with Session(engine) as db, db.begin():
    inst = db.scalars(
        select(Instrument).where(Instrument.normalized_symbol == SYM_A)
    ).one()
    batch = _batch(SYM_A, [DAY])
    replay = insert_reference_daily_batch(
        db, inst.id, batch, now=FETCHED, allow_write=True,
    )
    assert (replay.inserted, replay.unchanged) == (0, 1)

print("FOLIOSENTRY_MD08C2_IDEMPOTENT_REPLAY_PASS")

# Cleanup synthetic data.
with Session(engine) as db, db.begin():
    db.execute(text(
        "DELETE FROM price_bar WHERE instrument_id IN "
        "(SELECT id FROM instrument WHERE normalized_symbol IN "
        f"('{SYM_A}', '{SYM_B}'))"
    ))
    db.execute(text(
        "DELETE FROM instrument WHERE normalized_symbol IN "
        f"('{SYM_A}', '{SYM_B}')"
    ))

print("FOLIOSENTRY_MD08C2_ISOLATED_POSTGRES_PASS")
