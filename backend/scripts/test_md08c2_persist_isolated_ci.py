"""MD08C2 isolated PostgreSQL persistence / concurrency checks.

Runs ONLY on dedicated GitHub Actions folio_ci loopback database (same guard
pattern as MD08B2 / MD03). No KIS, no real assets, no production MiniPC DB.

Proves:
1. Fresh INSERT of RAW/PARTIAL reference bars + identical re-insert unchanged
2. After new INSERT, mid-batch conflict rolls back the *new* row too
3. Concurrent same instrument/date/source/basis → 1 inserted + 1 unchanged, 1 row
4. Collector + session_factory + progress store: commit/progress fault → same-window replay
5. Worker threads join + finally cleanup

FakeStore unit tests must NOT be cited as this PASS.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import os
import tempfile
import threading

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.database import get_engine
from app.kis_readonly import KisCredentials
from app.kis_shared_state import KisSharedState, MIN_QUOTE_GAP
from app.market_data import InstrumentIdentity, normalize_kis_daily_response
from app.md08_execution_safety import Md08ExecutionSafetyController
from app.md08_long_history_collector import (
    BoundPilotInstrument,
    CollectorError,
    Md08LongHistoryCollector,
    PILOT_DB_IDENTITIES,
    _PersistHooks,
    revalidate_instrument_row,
)
from app.md08_long_history_planner import (
    AUTO_REQUEST_CAP,
    Md06ScheduleInput,
    PilotApproval,
    plan_instrument,
)
from app.md08_progress_store import Md08ProgressStore, instrument_key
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
# Prior weekdays only (validate_reference_batch rejects weekend/future).
# 2026-11-19 Thu … 2026-11-16 Mon … 2026-11-13 Fri (same pads MD03 uses).
DAY = date(2026, 11, 19)
DAY2 = date(2026, 11, 18)
DAY3 = date(2026, 11, 17)
DAY_NEW = date(2026, 11, 16)  # Monday — not 11/14 Saturday
DAY4 = date(2026, 11, 13)
# Valid KR 6-digit pads (market_data contract); avoid MD08B2 880001–880003.
SYM_A = "880010"
SYM_B = "880011"
PILOT_SYM = "005930"
PILOT_KEY = instrument_key("KR", PILOT_SYM)

for _d in (DAY, DAY2, DAY3, DAY_NEW, DAY4):
    if _d.weekday() >= 5:
        raise SystemExit(f"MD08C2_FIXTURE_WEEKEND_FORBIDDEN:{_d.isoformat()}")

_OHLC = {
    "stck_oprc": "100",
    "stck_hgpr": "110",
    "stck_lwpr": "90",
    "stck_clpr": "105",
    "acml_vol": "123456",
}

APPROVAL = PilotApproval(
    scope="PILOT_1Y_005930_AAPL",
    approval_id="owner-pilot-1y-ci-001",
    approved_depth="1Y",
    approved_instruments=(("KR", "005930"), ("US", "AAPL")),
)
KEY = KisCredentials("synthetic-appkey", "synthetic-appsecret")
QUIET = datetime(2026, 12, 1, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))


class _ExpectCollectorCrash:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            raise AssertionError("expected CollectorError")
        if not issubclass(exc_type, CollectorError):
            return False
        if "MD08_C2_INJECTED_CRASH_AFTER_COMMIT" not in str(exc):
            raise AssertionError(f"unexpected CollectorError: {exc}")
        return True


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


def _cleanup_symbols(db: Session, symbols: tuple[str, ...]) -> None:
    listed = ", ".join(f"'{s}'" for s in symbols)
    db.execute(text(
        "DELETE FROM price_bar WHERE instrument_id IN "
        f"(SELECT id FROM instrument WHERE normalized_symbol IN ({listed}))"
    ))
    db.execute(text(
        f"DELETE FROM instrument WHERE normalized_symbol IN ({listed})"
    ))


def _count_bars(db: Session, instrument_id, day: date | None = None) -> int:
    stmt = select(func.count()).select_from(PriceBar).where(
        PriceBar.instrument_id == instrument_id,
    )
    if day is not None:
        stmt = stmt.where(PriceBar.session_date == day)
    return int(db.scalars(stmt).one())


def _weekdays(start: date, end: date) -> list[date]:
    out: list[date] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


class Clock:
    def __init__(self, value: datetime):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds: float):
        self.value = self.value + timedelta(seconds=seconds)


class Mono:
    def __init__(self, start: float = 1000.0):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, seconds: float):
        self.value += seconds


class StubTransport:
    md08c2_synthetic_transport = True
    md08c2_cancellable = True

    def __init__(self, payload):
        self.payload = payload
        self._cancel = threading.Event()

    def cancel_in_flight(self) -> None:
        self._cancel.set()

    def __call__(self, method, path, headers, params=None, body=None):
        if "oauth2" in path or path.endswith("/tokenP") or "token" in path:
            return {"access_token": "synthetic-token-123456", "expires_in": 86400}
        return self.payload


def _sched(market: str, *, targets: int = 2) -> Md06ScheduleInput:
    return Md06ScheduleInput(
        market=market,
        in_collection_window=False,
        timer_active=False,
        collector_lock_held=False,
        active_target_count=targets,
        schedule_clarity="KNOWN",
        next_timer_fire_at=None,
    )


engine = get_engine()
assert engine.dialect.name == "postgresql"

_ALL_SYMS = (SYM_A, SYM_B, PILOT_SYM)
threads: list[threading.Thread] = []

try:
    with Session(engine) as db, db.begin():
        _cleanup_symbols(db, _ALL_SYMS)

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

    assert instrument_id is not None

    # Mid-batch conflict after a *new* INSERT in the same batch must roll back
    # the new row as well (repository savepoint atomicity).
    with Session(engine) as db, db.begin():
        count_before = _count_bars(db, instrument_id)
        assert count_before == 1  # DAY only
        mixed = _batch(SYM_A, [DAY_NEW, DAY])
        day_bar = mixed.bars[1]
        conflict_batch = replace(mixed, bars=(
            mixed.bars[0],
            replace(day_bar, close=day_bar.close + 1),
        ))
        try:
            with db.begin_nested():
                insert_reference_daily_batch(
                    db, instrument_id, conflict_batch, now=FETCHED, allow_write=True,
                )
        except PriceBarStorageError as exc:
            assert str(exc) == "PRICE_BAR_CONFLICT_NEEDS_REVIEW"
        else:
            raise AssertionError("conflict must fail closed")
        assert _count_bars(db, instrument_id) == count_before
        assert _count_bars(db, instrument_id, DAY_NEW) == 0

    print("FOLIOSENTRY_MD08C2_INSERT_UNCHANGED_CONFLICT_PASS")

    # Concurrent same instrument/date/source/basis → one insert + one unchanged.
    barrier = threading.Barrier(2)
    results: list[tuple[int, int]] = []
    errors: list[str] = []

    def _same_key_writer() -> None:
        try:
            with Session(engine) as db, db.begin():
                barrier.wait(timeout=10)
                write = insert_reference_daily_batch(
                    db, instrument_id, _batch(SYM_A, [DAY3]), now=FETCHED, allow_write=True,
                )
                results.append((write.inserted, write.unchanged))
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))

    t1 = threading.Thread(target=_same_key_writer)
    t2 = threading.Thread(target=_same_key_writer)
    threads.extend([t1, t2])
    t1.start()
    t2.start()
    t1.join(15)
    t2.join(15)
    assert not t1.is_alive() and not t2.is_alive()
    assert not errors, errors
    assert sorted(results) == [(0, 1), (1, 0)]
    with Session(engine) as db:
        assert _count_bars(db, instrument_id, DAY3) == 1

    print("FOLIOSENTRY_MD08C2_CONCURRENT_SAME_KEY_PASS")

    # Distinct-session concurrent inserts.
    barrier2 = threading.Barrier(2)
    errors2: list[str] = []

    def _distinct_writer(symbol: str, day: date) -> None:
        try:
            with Session(engine) as db, db.begin():
                inst_row = db.scalars(
                    select(Instrument).where(Instrument.normalized_symbol == symbol)
                ).one_or_none()
                if inst_row is None:
                    inst_row = Instrument(
                        market="KR", exchange_mic="XKRX", symbol=symbol,
                        normalized_symbol=symbol, name=f"MD08C2 {symbol}",
                        currency="KRW", asset_type="STOCK", timezone="Asia/Seoul",
                    )
                    db.add(inst_row)
                    db.flush()
                barrier2.wait(timeout=10)
                insert_reference_daily_batch(
                    db, inst_row.id, _batch(symbol, [day]), now=FETCHED, allow_write=True,
                )
        except Exception as exc:  # noqa: BLE001
            errors2.append(str(exc))

    td1 = threading.Thread(target=_distinct_writer, args=(SYM_A, DAY4))
    td2 = threading.Thread(target=_distinct_writer, args=(SYM_B, DAY4))
    threads.extend([td1, td2])
    td1.start()
    td2.start()
    td1.join(15)
    td2.join(15)
    assert not td1.is_alive() and not td2.is_alive()
    assert not errors2, errors2
    with Session(engine) as db:
        a = db.scalars(select(func.count()).select_from(PriceBar).join(Instrument).where(
            Instrument.normalized_symbol == SYM_A, PriceBar.session_date == DAY4,
        )).one()
        b = db.scalars(select(func.count()).select_from(PriceBar).join(Instrument).where(
            Instrument.normalized_symbol == SYM_B, PriceBar.session_date == DAY4,
        )).one()
        assert a == 1 and b == 1

    print("FOLIOSENTRY_MD08C2_CONCURRENT_INSERT_PASS")

    # Collector + session_factory + progress store: progress fault → same-window replay.
    with Session(engine) as db, db.begin():
        pilot = Instrument(
            market="KR", exchange_mic="XKRX", symbol=PILOT_SYM,
            normalized_symbol=PILOT_SYM, name="MD08C2 pilot synthetic",
            currency="KRW", asset_type="STOCK", timezone="Asia/Seoul",
        )
        db.add(pilot)
        db.flush()
        pilot_id = pilot.id

    with tempfile.TemporaryDirectory(prefix="md08c2-ci-") as tmp:
        root = Path(tmp)
        md06 = root / "md06"
        md08 = root / "md08"
        md06.mkdir(mode=0o700)
        md08.mkdir(mode=0o700)
        wall = Clock(QUIET)
        mono = Mono()
        shared = KisSharedState(
            md06, clock=lambda: wall().timestamp(), request_cap=AUTO_REQUEST_CAP,
        )
        store = Md08ProgressStore(md08, clock=wall)
        plans = (
            plan_instrument(
                "KR", "005930", target_end=date(2026, 12, 1), depth="1Y", approval=APPROVAL,
            ),
            plan_instrument(
                "US", "AAPL", target_end=date(2026, 12, 1), depth="1Y", approval=APPROVAL,
            ),
        )
        store.create_job(approval=APPROVAL, plans=plans)
        window = store.current_window(PILOT_KEY)
        assert window is not None
        days = _weekdays(window.start, window.end)[:3]
        assert days
        payload = {
            "rt_cd": "0",
            "output2": [
                {"stck_bsop_date": d.strftime("%Y%m%d"), **_OHLC}
                for d in days
            ],
        }

        ctrl = Md08ExecutionSafetyController(
            md06_state_dir=md06,
            progress_store=store,
            shared_state=shared,
            enabled=True,
            allow_new_token=True,
            approval=APPROVAL,
            clock=wall,
            request_cap=AUTO_REQUEST_CAP,
            max_windows_per_slice=2,
            slice_wall_seconds=600.0,
            transport_timeout_seconds=15.0,
            sleeper=lambda _s: None,
            mono_clock=mono,
        )
        bound_pilot = BoundPilotInstrument(
            key=PILOT_KEY,
            instrument_id=pilot_id,
            identity=PILOT_DB_IDENTITIES[PILOT_KEY],
        )
        boom = {"n": 0}

        def after_commit():
            boom["n"] += 1
            if boom["n"] == 1:
                raise CollectorError("MD08_C2_INJECTED_CRASH_AFTER_COMMIT")

        collector = Md08LongHistoryCollector(
            controller=ctrl,
            progress_store=store,
            resolve_instrument=lambda key: (
                bound_pilot if key == PILOT_KEY
                else (_ for _ in ()).throw(CollectorError("MD08_C2_INSTRUMENT_OUTSIDE_PILOT"))
            ),
            approval=APPROVAL,
            session_factory=lambda: Session(engine),
            enabled=True,
            overall_timeout_seconds=15.0,
            mono_clock=mono,
            wall_clock=lambda: FETCHED,
            hooks=_PersistHooks(after_commit_before_progress=after_commit),
        )
        with ctrl.execution_lock():
            ctrl.start_or_resume_wait()
            stub = StubTransport(payload)
            with _ExpectCollectorCrash():
                collector.collect_current_window(
                    PILOT_KEY, credentials=KEY, transport=stub,
                    schedule_provider=lambda: (_sched("KR"), _sched("US")),
                    live_enabled=True,
                )
            assert store.load_progress(PILOT_KEY).windows_done == 0
            ctrl.recover_stale_running(PILOT_KEY)
            wall.advance(MIN_QUOTE_GAP + 0.05)
            mono.advance(MIN_QUOTE_GAP + 0.05)
            result = collector.collect_current_window(
                PILOT_KEY, credentials=KEY, transport=StubTransport(payload),
                schedule_provider=lambda: (_sched("KR"), _sched("US")),
                live_enabled=True,
            )
            assert result.counts_are_exact_first_insert is False
            assert store.load_progress(PILOT_KEY).windows_done == 1
            with Session(engine) as db:
                assert _count_bars(db, pilot_id) == len(days)

    print("FOLIOSENTRY_MD08C2_COLLECTOR_SESSION_REPLAY_PASS")

    with Session(engine) as db, db.begin():
        inst_a = db.scalars(
            select(Instrument).where(Instrument.normalized_symbol == SYM_A)
        ).one()
        replay = insert_reference_daily_batch(
            db, inst_a.id, _batch(SYM_A, [DAY]), now=FETCHED, allow_write=True,
        )
        assert (replay.inserted, replay.unchanged) == (0, 1)

    print("FOLIOSENTRY_MD08C2_IDEMPOTENT_REPLAY_PASS")
    print("FOLIOSENTRY_MD08C2_ISOLATED_POSTGRES_PASS")

finally:
    for t in threads:
        if t.is_alive():
            t.join(5)
            assert not t.is_alive(), "worker thread failed to terminate"
    with Session(engine) as db, db.begin():
        _cleanup_symbols(db, _ALL_SYMS)
