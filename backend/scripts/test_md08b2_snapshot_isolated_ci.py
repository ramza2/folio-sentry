"""MD08B2 isolated PostgreSQL SIG03 read-snapshot concurrency checks.

Runs ONLY on dedicated GitHub Actions / local folio_ci loopback database.
No KIS, no real assets, no production MiniPC DB. Synthetic DML is deleted.

Proves:
1. COUNT(*) OVER() + ORDER BY DESC LIMIT 120 share one statement snapshot.
2. Under concurrent latest/older inserts, total/selected stay consistent.
3. Split COUNT then SELECT can disagree (contrast only; production uses OVER()).

SQLite unit tests must NOT be cited as PG concurrency PASS.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import os
import threading
import time

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.database import get_engine
from app.md07_reference_history import _raw_partial_filters, _snapshot_stmt
from app.portfolio_models import Instrument
from app.price_models import PriceBar
from app.reference_backtest_stats import MAX_INPUT_BARS

if not (
    os.environ.get("FOLIOSENTRY_MD08B2_ISOLATED_DB_TEST") == "yes"
    and os.environ.get("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
    and os.environ.get("FOLIOSENTRY_DB_NAME") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_USER") == "folio_ci"
):
    raise SystemExit("MD08B2_ISOLATED_CI_GUARD_REQUIRED")

FIXED_NOW = datetime(2026, 11, 28, 3, 0, tzinfo=timezone.utc)
LATEST_ALLOWED = date(2026, 11, 27)
MAX_INPUT = MAX_INPUT_BARS
assert MAX_INPUT == 120


def _weekdays_ending(end: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return list(reversed(days))


def _add_bars(db: Session, instrument_id, days: list[date], *, close: str = "100") -> None:
    value = Decimal(close)
    for day in days:
        db.add(PriceBar(
            instrument_id=instrument_id, timeframe="1d", session_date=day,
            price_basis="RAW", open=value, high=value + 1, low=value - 1,
            close=value, volume=100, source="KIS",
            fetched_at=FIXED_NOW, source_observed_at=None, is_final=False,
            quality_status="PARTIAL",
        ))


def _assert_snapshot_rows(rows) -> tuple[int, list[date]]:
    if not rows:
        return 0, []
    total = int(rows[0].snapshot_total)
    selected = [row[0].session_date for row in rows]
    assert len(selected) == min(total, MAX_INPUT)
    assert total >= len(selected)
    if total > MAX_INPUT:
        assert len(selected) == MAX_INPUT
    assert selected == sorted(selected, reverse=True)
    assert len(set(selected)) == len(selected)
    for row in rows:
        assert int(row.snapshot_total) == total
    return total, selected


def _unused_weekdays(existing: set[date], *, start: date, count: int,
                     step: int = -1) -> list[date]:
    out: list[date] = []
    cursor = start
    while len(out) < count:
        if cursor.weekday() < 5 and cursor not in existing and cursor <= LATEST_ALLOWED:
            out.append(cursor)
        cursor += timedelta(days=step)
    return out


engine = get_engine()
assert engine.dialect.name == "postgresql"

# Fresh synthetic symbols for this run.
with Session(engine) as db, db.begin():
    db.execute(text(
        "DELETE FROM price_bar WHERE instrument_id IN "
        "(SELECT id FROM instrument WHERE normalized_symbol IN "
        "('880001','880002','880003'))"
    ))
    db.execute(text(
        "DELETE FROM instrument WHERE normalized_symbol IN "
        "('880001','880002','880003')"
    ))

with Session(engine) as db:
    instrument = Instrument(
        market="KR", exchange_mic="XKRX", symbol="880001",
        normalized_symbol="880001", name="MD08B2 synthetic only",
        currency="KRW", asset_type="STOCK", timezone="Asia/Seoul",
    )
    db.add(instrument)
    db.flush()
    instrument_id = instrument.id
    filters = _raw_partial_filters(instrument_id, LATEST_ALLOWED)

    empty_rows = db.execute(_snapshot_stmt(filters)).all()
    total, selected = _assert_snapshot_rows(empty_rows)
    assert (total, selected) == (0, [])
    print("FOLIOSENTRY_MD08B2_EMPTY_SNAPSHOT_PASS")

    matching_days = _weekdays_ending(LATEST_ALLOWED, 60)
    _add_bars(db, instrument_id, matching_days)

    other = Instrument(
        market="KR", exchange_mic="XKRX", symbol="880002",
        normalized_symbol="880002", name="MD08B2 other synthetic",
        currency="KRW", asset_type="STOCK", timezone="Asia/Seoul",
    )
    db.add(other)
    db.flush()
    _add_bars(db, other.id, _weekdays_ending(LATEST_ALLOWED, 40), close="50")

    for day in _weekdays_ending(LATEST_ALLOWED - timedelta(days=200), 10):
        value = Decimal("70")
        db.add(PriceBar(
            instrument_id=instrument_id, timeframe="1d", session_date=day,
            price_basis="ADJUSTED", open=value, high=value + 1, low=value - 1,
            close=value, volume=100, source="KIS",
            fetched_at=FIXED_NOW, source_observed_at=None, is_final=False,
            quality_status="PARTIAL",
        ))
    future = LATEST_ALLOWED + timedelta(days=3)
    while future.weekday() >= 5:
        future += timedelta(days=1)
    db.add(PriceBar(
        instrument_id=instrument_id, timeframe="1d", session_date=future,
        price_basis="RAW", open=Decimal("100"), high=Decimal("101"),
        low=Decimal("99"), close=Decimal("100"), volume=100, source="KIS",
        fetched_at=FIXED_NOW + timedelta(days=5), source_observed_at=None,
        is_final=False, quality_status="PARTIAL",
    ))
    db.flush()

    rows60 = db.execute(_snapshot_stmt(filters)).all()
    total60, selected60 = _assert_snapshot_rows(rows60)
    assert total60 == 60
    assert selected60[0] == matching_days[-1]
    assert selected60[-1] == matching_days[0]
    print("FOLIOSENTRY_MD08B2_FILTER_ISOLATION_PASS")

    extra = _weekdays_ending(matching_days[0] - timedelta(days=1), 61)
    _add_bars(db, instrument_id, extra, close="90")
    db.flush()
    rows121 = db.execute(_snapshot_stmt(filters)).all()
    total121, selected121 = _assert_snapshot_rows(rows121)
    assert total121 == 121
    assert len(selected121) == 120
    all_days = sorted(matching_days + extra)
    assert selected121[0] == all_days[-1]
    assert selected121[-1] == all_days[-120]
    print("FOLIOSENTRY_MD08B2_TRUNCATION_121_PASS")

    more = _weekdays_ending(extra[0] - timedelta(days=1), 79)
    _add_bars(db, instrument_id, more, close="80")
    db.flush()
    rows200 = db.execute(_snapshot_stmt(filters)).all()
    total200, selected200 = _assert_snapshot_rows(rows200)
    assert total200 == 200
    assert len(selected200) == 120
    print("FOLIOSENTRY_MD08B2_LARGE_200_PASS")
    db.commit()

with Session(engine) as db, db.begin():
    instrument_id = db.scalars(
        select(Instrument.id).where(Instrument.normalized_symbol == "880001")
    ).one()
    filters = _raw_partial_filters(instrument_id, LATEST_ALLOWED)
    # Reset to 100 bars ending before LATEST_ALLOWED so writers can insert both
    # newer (toward latest_allowed) and older rows during concurrent reads.
    db.execute(text("DELETE FROM price_bar WHERE instrument_id = :iid"),
               {"iid": instrument_id})
    seed_end = LATEST_ALLOWED - timedelta(days=40)
    while seed_end.weekday() >= 5:
        seed_end -= timedelta(days=1)
    _add_bars(db, instrument_id, _weekdays_ending(seed_end, 100), close="100")

with Session(engine) as db:
    baseline_total = int(db.scalar(
        select(func.count()).select_from(PriceBar).where(*filters)
    ) or 0)
    assert baseline_total == 100

errors: list[str] = []
observations: list[tuple[int, int]] = []
stop = threading.Event()
start_barrier = threading.Barrier(4)


def _reader_loop() -> None:
    start_barrier.wait()
    while not stop.is_set():
        try:
            with Session(engine) as session:
                rows = session.execute(_snapshot_stmt(filters)).all()
                total, selected = _assert_snapshot_rows(rows)
                observations.append((total, len(selected)))
                if total < len(selected):
                    errors.append(f"total_lt_selected:{total}<{len(selected)}")
        except Exception as exc:  # noqa: BLE001 — collect for final assert
            errors.append(f"reader:{type(exc).__name__}:{exc}")
        time.sleep(0.002)


def _writer_near_latest() -> None:
    start_barrier.wait()
    with Session(engine) as session:
        existing = set(session.scalars(
            select(PriceBar.session_date).where(
                PriceBar.instrument_id == instrument_id,
                PriceBar.price_basis == "RAW",
                PriceBar.session_date <= LATEST_ALLOWED,
            )
        ).all())
    # Prefer dates near the latest allowed bound that are not yet present.
    for day in _unused_weekdays(existing, start=LATEST_ALLOWED, count=40, step=-1):
        if stop.is_set():
            break
        try:
            with Session(engine) as session, session.begin():
                _add_bars(session, instrument_id, [day], close="110")
        except Exception as exc:  # noqa: BLE001
            message = str(exc).lower()
            if "uq_price_bar" not in message and "unique" not in message:
                errors.append(f"writer_latest:{type(exc).__name__}:{exc}")
        time.sleep(0.003)


def _writer_older() -> None:
    start_barrier.wait()
    with Session(engine) as session:
        oldest = session.scalar(
            select(func.min(PriceBar.session_date)).where(
                PriceBar.instrument_id == instrument_id,
                PriceBar.price_basis == "RAW",
                PriceBar.session_date <= LATEST_ALLOWED,
            )
        )
        existing = set(session.scalars(
            select(PriceBar.session_date).where(
                PriceBar.instrument_id == instrument_id,
                PriceBar.price_basis == "RAW",
            )
        ).all())
    start = (oldest or LATEST_ALLOWED) - timedelta(days=1)
    for day in _unused_weekdays(existing, start=start, count=40, step=-1):
        if stop.is_set():
            break
        try:
            with Session(engine) as session, session.begin():
                _add_bars(session, instrument_id, [day], close="60")
        except Exception as exc:  # noqa: BLE001
            message = str(exc).lower()
            if "uq_price_bar" not in message and "unique" not in message:
                errors.append(f"writer_older:{type(exc).__name__}:{exc}")
        time.sleep(0.003)


threads = [
    threading.Thread(target=_reader_loop, name="md08b2-r0"),
    threading.Thread(target=_reader_loop, name="md08b2-r1"),
    threading.Thread(target=_writer_near_latest, name="md08b2-w-latest"),
    threading.Thread(target=_writer_older, name="md08b2-w-older"),
]
for thread in threads:
    thread.start()
time.sleep(1.5)
stop.set()
for thread in threads:
    thread.join(timeout=10)

assert not errors, errors
assert len(observations) >= 20, len(observations)
assert any(total > baseline_total for total, _ in observations), observations[:5]
assert all(total >= selected for total, selected in observations)
assert all(selected == min(total, MAX_INPUT) for total, selected in observations)
print("FOLIOSENTRY_MD08B2_CONCURRENT_INSERT_SNAPSHOT_PASS")
print(f"MD08B2_CONCURRENT_OBSERVATIONS={len(observations)}")

# Deterministic contrast on a fresh under-120 instrument: split COUNT/SELECT race.
with Session(engine) as db, db.begin():
    race_inst = Instrument(
        market="KR", exchange_mic="XKRX", symbol="880003",
        normalized_symbol="880003", name="MD08B2 race synthetic",
        currency="KRW", asset_type="STOCK", timezone="Asia/Seoul",
    )
    db.add(race_inst)
    db.flush()
    race_id = race_inst.id
    _add_bars(db, race_id, _weekdays_ending(LATEST_ALLOWED, 50), close="100")

race_filters = _raw_partial_filters(race_id, LATEST_ALLOWED)
reader_ready = threading.Event()
writer_done = threading.Event()
split_result: dict[str, int] = {}
over_result: dict[str, int] = {}


def _split_count_select_race() -> None:
    with engine.connect() as conn:
        conn.execute(text("BEGIN"))
        total = conn.execute(
            text(
                "SELECT count(*) FROM price_bar "
                "WHERE instrument_id = :iid AND timeframe = '1d' "
                "AND price_basis = 'RAW' AND source = 'KIS' "
                "AND quality_status = 'PARTIAL' AND is_final = false "
                "AND source_observed_at IS NULL AND session_date <= :latest"
            ),
            {"iid": race_id, "latest": LATEST_ALLOWED},
        ).scalar_one()
        reader_ready.set()
        assert writer_done.wait(timeout=10)
        selected = conn.execute(
            text(
                "SELECT session_date FROM price_bar "
                "WHERE instrument_id = :iid AND timeframe = '1d' "
                "AND price_basis = 'RAW' AND source = 'KIS' "
                "AND quality_status = 'PARTIAL' AND is_final = false "
                "AND source_observed_at IS NULL AND session_date <= :latest "
                "ORDER BY session_date DESC LIMIT 120"
            ),
            {"iid": race_id, "latest": LATEST_ALLOWED},
        ).fetchall()
        conn.execute(text("ROLLBACK"))
        split_result["total"] = int(total)
        split_result["selected"] = len(selected)


def _burst_older_inserts() -> None:
    assert reader_ready.wait(timeout=10)
    with Session(engine) as session:
        existing = set(session.scalars(
            select(PriceBar.session_date).where(
                PriceBar.instrument_id == race_id,
                PriceBar.price_basis == "RAW",
            )
        ).all())
        oldest = min(existing)
    batch = _unused_weekdays(
        existing, start=oldest - timedelta(days=1), count=80, step=-1,
    )
    with Session(engine) as session, session.begin():
        _add_bars(session, race_id, batch, close="55")
    writer_done.set()


t_reader = threading.Thread(target=_split_count_select_race)
t_writer = threading.Thread(target=_burst_older_inserts)
t_reader.start()
t_writer.start()
t_reader.join(timeout=15)
t_writer.join(timeout=15)
assert split_result["total"] == 50, split_result
assert split_result["selected"] == MAX_INPUT, split_result
assert split_result["total"] < split_result["selected"], split_result
print("FOLIOSENTRY_MD08B2_SPLIT_COUNT_SELECT_RACE_DEMONSTRATED")

# Production single-statement OVER() on the same raced table stays consistent.
with Session(engine) as session:
    rows = session.execute(_snapshot_stmt(race_filters)).all()
    total, selected = _assert_snapshot_rows(rows)
    over_result["total"] = total
    over_result["selected"] = len(selected)
assert over_result["total"] == 130  # 50 + 80
assert over_result["selected"] == MAX_INPUT
assert over_result["total"] > over_result["selected"]
print("FOLIOSENTRY_MD08B2_OVER_SNAPSHOT_CONSISTENT_AFTER_INSERT_PASS")

# During-insert consistency: readers while another burst commits.
during_errors: list[str] = []
during_obs: list[tuple[int, int]] = []
during_stop = threading.Event()
during_barrier = threading.Barrier(3)


def _during_reader() -> None:
    during_barrier.wait()
    while not during_stop.is_set():
        try:
            with Session(engine) as session:
                rows = session.execute(_snapshot_stmt(race_filters)).all()
                total, selected = _assert_snapshot_rows(rows)
                during_obs.append((total, len(selected)))
        except Exception as exc:  # noqa: BLE001
            during_errors.append(str(exc))
        time.sleep(0.001)


def _during_writer() -> None:
    during_barrier.wait()
    with Session(engine) as session:
        existing = set(session.scalars(
            select(PriceBar.session_date).where(
                PriceBar.instrument_id == race_id,
                PriceBar.price_basis == "RAW",
            )
        ).all())
        oldest = min(existing)
    for day in _unused_weekdays(
            existing, start=oldest - timedelta(days=1), count=50, step=-1):
        if during_stop.is_set():
            break
        with Session(engine) as session, session.begin():
            _add_bars(session, race_id, [day], close="40")
        time.sleep(0.002)
    during_stop.set()


dt_threads = [
    threading.Thread(target=_during_reader),
    threading.Thread(target=_during_reader),
    threading.Thread(target=_during_writer),
]
for thread in dt_threads:
    thread.start()
for thread in dt_threads:
    thread.join(timeout=20)
assert not during_errors, during_errors
assert during_obs
assert all(total >= selected for total, selected in during_obs)
assert all(selected == min(total, MAX_INPUT) for total, selected in during_obs)
print("FOLIOSENTRY_MD08B2_DURING_INSERT_SNAPSHOT_PASS")

with Session(engine) as db, db.begin():
    db.execute(text(
        "DELETE FROM price_bar WHERE instrument_id IN "
        "(SELECT id FROM instrument WHERE normalized_symbol IN "
        "('880001','880002','880003'))"
    ))
    db.execute(text(
        "DELETE FROM instrument WHERE normalized_symbol IN "
        "('880001','880002','880003')"
    ))

with Session(engine) as db:
    assert db.scalar(
        select(func.count()).select_from(Instrument).where(
            Instrument.normalized_symbol.in_(("880001", "880002", "880003"))
        )
    ) == 0

print("FOLIOSENTRY_MD08B2_ISOLATED_CLEANUP_PASS")
print("FOLIOSENTRY_MD08B2_PG_CONCURRENCY_PASS")
