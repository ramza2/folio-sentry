"""Reference conflict guard regression tests against synthetic SQLite fixtures.

PostgreSQL MVCC is verified separately in the isolated integration job.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, text
from sqlalchemy.orm import Session

from app import portfolio_api, md07_reference_history as history
from app.main import app
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_models import PriceBar
from app.price_conflict_models import PRICE_CONFLICT as C, PRICE_RESOLUTION as R

client = TestClient(app)
NOW = datetime(2026, 11, 28, 3, tzinfo=timezone.utc)
END = date(2026, 11, 27)
CODE = "REFERENCE_PRICE_CONFLICT_REVIEW_REQUIRED"


@pytest.fixture
def enabled(monkeypatch):
    for flag in ("FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED",
                 "FOLIOSENTRY_SIG01_REFERENCE_INDICATORS_ENABLED",
                 "FOLIOSENTRY_SIG02_REFERENCE_ASSESSMENT_ENABLED",
                 "FOLIOSENTRY_SIG03_REFERENCE_BACKTEST_ENABLED"):
        monkeypatch.setenv(flag, "yes")
    monkeypatch.setattr(history, "get_engine", portfolio_api.get_engine)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(history, "datetime", FrozenDateTime)


def make_tracked(symbol, count):
    days = []
    day = END
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    with Session(portfolio_api.get_engine()) as db, db.begin():
        instrument = Instrument(
            market="KR", exchange_mic="XKRX", symbol=symbol, normalized_symbol=symbol,
            name="synthetic conflict test", currency="KRW", asset_type="STOCK", timezone="Asia/Seoul")
        db.add(instrument)
        db.flush()
        tracked = TrackedInstrument(instrument_id=instrument.id, kind="WATCH")
        db.add(tracked)
        db.flush()
        tid = tracked.id
        rows = [PriceBar(
            instrument_id=instrument.id, timeframe="1d", session_date=day, price_basis="RAW",
            open=Decimal("100"), high=Decimal("110"), low=Decimal("90"),
            close=Decimal("105"), volume=123, source="KIS", fetched_at=NOW,
            source_observed_at=None, quality_status="PARTIAL", is_final=False)
            for day in reversed(days)]
        db.add_all(rows)
        db.flush()
        return tid, [(row.id, row.session_date) for row in rows]


def add_conflict(bar_id, *, incoming_close=106, decision=None):
    cid = uuid4()
    with Session(portfolio_api.get_engine()) as db, db.begin():
        old = dict(open=100, high=110, low=90, close=105, volume=123)
        new = {**old, "close": incoming_close}
        db.execute(insert(C).values(
            id=cid, price_bar_id=bar_id, old_fetched_at=NOW,
            incoming_fetched_at=NOW+timedelta(seconds=1), detected_at=NOW+timedelta(seconds=1),
            **{"old_"+k:v for k,v in old.items()},
            **{"incoming_"+k:v for k,v in new.items()},
        ))
        if decision is not None:
            db.execute(insert(R).values(conflict_id=cid, approval_id=uuid4(),
                                       decision=decision, evidence_sha256="a"*64,
                                       resolved_at=NOW+timedelta(seconds=2)))
    return cid


def get(tid, suffix):
    return client.get(f"/api/v1/tracked/{tid}/reference-{suffix}")


def blocked(tid, suffix):
    response = get(tid, suffix)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == CODE
    assert set(response.json()) == {"error"}
    assert response.headers["cache-control"] == "no-store"


def test_selected_conflicts_block_all_computations_and_other_instrument_is_clear(enabled, monkeypatch):
    tid, rows = make_tracked("880031", 65)
    other, _ = make_tracked("880032", 65)
    bid, day = rows[-1]
    add_conflict(bid)
    add_conflict(bid, incoming_close=107)  # two candidate pairs, one chart date
    add_conflict(rows[-2][0], decision="KEEP_EXISTING")
    data = get(tid, "history?days=90").json()
    assert data["conflict_review_status"] == "REVIEW_REQUIRED"
    assert data["conflict_dates"] == [day.isoformat()]
    assert data["stored_rows"] == len(data["bars"])
    assert Decimal(data["bars"][-1]["close"]) == 105
    clean = get(other, "history").json()
    assert clean["conflict_review_status"] == "NO_PENDING_CONFLICTS"
    assert clean["conflict_dates"] == []
    for suffix in ("indicators", "assessment", "backtest?include_evaluations=true"):
        assert get(other, suffix).status_code == 200

    def forbidden(*a, **kw):
        pytest.fail("conflicting inputs must never reach calculation")
    for name in ("calculate_reference_indicators", "assess_reference_trend",
                 "diagnose_reference_data_readiness", "compute_reference_backtest_stats"):
        monkeypatch.setattr(history, name, forbidden)
    for suffix in ("indicators?days=30", "indicators?days=90", "assessment",
                   "backtest?include_evaluations=true"):
        blocked(tid, suffix)


def test_warmup_conflict_outside_30_day_display_still_blocks(enabled):
    tid, rows = make_tracked("880033", 65)
    bid, day = next((bid, day) for bid, day in rows
                    if END-timedelta(days=70) <= day <= END-timedelta(days=40))
    add_conflict(bid)
    assert get(tid, "history?days=30").json()["conflict_review_status"] == "NO_PENDING_CONFLICTS"
    assert get(tid, "history?days=90").json()["conflict_dates"] == [day.isoformat()]
    blocked(tid, "indicators?days=30")
    blocked(tid, "assessment")
    blocked(tid, "backtest")


def test_truncation_scope_and_resolved_candidates(enabled):
    tid, rows = make_tracked("880034", 121)
    add_conflict(rows[0][0])  # excluded from latest 120 and 90-day input
    cid = add_conflict(rows[-1][0])
    add_conflict(rows[-2][0], decision="KEEP_EXISTING")
    blocked(tid, "backtest")
    with Session(portfolio_api.get_engine()) as db, db.begin():
        db.execute(insert(R).values(conflict_id=cid, approval_id=uuid4(),
                                   decision="KEEP_EXISTING", evidence_sha256="b"*64,
                                   resolved_at=NOW+timedelta(seconds=2)))
    assert get(tid, "history").json()["conflict_review_status"] == "NO_PENDING_CONFLICTS"
    assert get(tid, "indicators").status_code == 200
    assert get(tid, "assessment").status_code == 200
    data = get(tid, "backtest").json()
    assert data["input_truncated"] and data["stored_before_truncation"] == 121
    assert data["replay_input_rows"] == 120
    assert data["trade_signal"] is None and not data["alert_allowed"]


def test_unavailable_ledger_fails_closed(enabled, monkeypatch):
    tid, _ = make_tracked("880035", 2)
    def unavailable(*a, **kw):
        raise ValueError("REFERENCE_CONFLICT_SCHEMA_UNSUPPORTED")
    monkeypatch.setattr(history, "begin_reference_snapshot", unavailable)
    for suffix in ("history", "indicators", "assessment", "backtest"):
        assert get(tid, suffix).status_code == 503


def test_missing_conflict_table_is_not_clean(enabled):
    tid, _ = make_tracked("880037", 1)
    # This disposable SQLite fixture is recreated per test.
    with Session(portfolio_api.get_engine()) as db, db.begin():
        db.execute(text("DROP TABLE price_bar_conflict_resolution"))
    for suffix in ("history", "indicators", "assessment", "backtest"):
        assert get(tid, suffix).status_code == 503
