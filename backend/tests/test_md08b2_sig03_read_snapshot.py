"""MD08B2: SIG03 COUNT(*) OVER() read-snapshot consistency (SQLite synthetic).

PostgreSQL concurrent-insert proof lives in
``scripts/test_md08b2_snapshot_isolated_ci.py``.
Do NOT treat this SQLite file as PG concurrency PASS.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import portfolio_api, md07_reference_history as history
from app.main import app
from app.md07_reference_history import _raw_partial_filters, _snapshot_stmt
from app.price_models import PriceBar
from app.reference_backtest_stats import MAX_INPUT_BARS

client = TestClient(app)

FIXED_NOW = datetime(2026, 11, 28, 3, 0, tzinfo=timezone.utc)
FIXED_END = date(2026, 11, 27)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED", "yes")
    monkeypatch.setenv("FOLIOSENTRY_SIG03_REFERENCE_BACKTEST_ENABLED", "yes")
    monkeypatch.setattr(history, "get_engine", portfolio_api.get_engine)


@pytest.fixture
def frozen_history_clock(monkeypatch):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return FIXED_NOW if tz is None else FIXED_NOW.astimezone(tz)

    monkeypatch.setattr(history, "datetime", FrozenDateTime)


def tracked(symbol: str = "000001"):
    headers = {
        "Origin": "http://testserver",
        "X-CSRF-Token": client.get("/api/v1/auth/me").json()["csrf_token"],
    }
    inst = client.post("/api/v1/instruments", headers=headers, json={
        "market": "KR", "exchange_mic": "XKRX", "symbol": symbol,
        "name": f"Synthetic {symbol}", "asset_type": "STOCK",
    })
    assert inst.status_code == 201
    row = client.post("/api/v1/tracked", headers=headers, json={
        "instrument_id": inst.json()["id"], "kind": "WATCH",
    })
    assert row.status_code == 201
    return UUID(inst.json()["id"]), row.json()["id"]


def path(tracked_id: str) -> str:
    return f"/api/v1/tracked/{tracked_id}/reference-backtest"


def _ending_weekdays(end: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return list(reversed(days))


def _seed_count(
    inst,
    count: int,
    *,
    end: date = FIXED_END,
    close: str = "100",
    price_basis: str = "RAW",
    fetched_at: datetime = FIXED_NOW,
):
    days = _ending_weekdays(end, count)
    with Session(portfolio_api.get_engine()) as db, db.begin():
        for day in days:
            value = Decimal(close)
            db.add(PriceBar(
                instrument_id=inst, timeframe="1d", session_date=day,
                price_basis=price_basis, open=value, high=value + 1, low=value - 1,
                close=value, volume=100, source="KIS",
                fetched_at=fetched_at, source_observed_at=None, is_final=False,
                quality_status="PARTIAL",
            ))
    return days


def _assert_snapshot_invariants(data: dict) -> None:
    total = data["stored_before_truncation"]
    selected = data["replay_input_rows"]
    truncated = data["input_truncated"]
    assert total >= selected
    assert selected == min(total, MAX_INPUT_BARS)
    assert truncated is (total > MAX_INPUT_BARS)
    if truncated:
        assert selected == MAX_INPUT_BARS
        assert total > selected
    else:
        assert total == selected
    assert data["readiness"]["total_stored_count"] == selected
    assert data["trade_signal"] is None
    assert data["alert_allowed"] is False
    assert data["reference_only"] is True
    assert data["signal_eligible"] is False
    assert data["analysis_eligible"] is False


def test_snapshot_stmt_uses_count_over_before_limit():
    """Compile-time contract: one statement with window count + DESC limit."""
    filters = _raw_partial_filters(uuid4(), FIXED_END)
    stmt = _snapshot_stmt(filters)
    sql = str(stmt.compile(compile_kwargs={"literal_binds": False})).lower()
    assert "count(*)" in sql
    assert " over " in sql or "over(" in sql
    assert "snapshot_total" in sql
    assert "order by" in sql
    assert "limit" in sql


@pytest.mark.parametrize("count", [0, 59, 60, 62, 120, 121, 200])
def test_snapshot_counts_empty_through_large(enabled, frozen_history_clock, count):
    inst, tracked_id = tracked()
    days = _seed_count(inst, count) if count else []
    response = client.get(path(tracked_id))
    assert response.status_code == 200
    data = response.json()
    _assert_snapshot_invariants(data)
    assert data["stored_before_truncation"] == count
    assert data["replay_input_rows"] == min(count, MAX_INPUT_BARS)
    if count == 0:
        assert data["replay_input_start_date"] is None
        assert data["replay_input_end_date"] is None
        assert data["input_truncated"] is False
    elif count <= MAX_INPUT_BARS:
        assert data["replay_input_start_date"] == days[0].isoformat()
        assert data["replay_input_end_date"] == days[-1].isoformat()
        assert data["input_truncated"] is False
    else:
        assert data["input_truncated"] is True
        assert data["replay_input_end_date"] == days[-1].isoformat()
        assert data["replay_input_start_date"] == days[-MAX_INPUT_BARS].isoformat()


def test_filter_isolation_other_instrument_adjusted_future(
        enabled, frozen_history_clock):
    """Non-matching rows must not change total or selected snapshot."""
    inst, tracked_id = tracked(symbol="000010")
    matching = _seed_count(inst, 60)
    other_inst, _ = tracked(symbol="000011")
    _seed_count(other_inst, 40, close="50")
    _seed_count(inst, 15, close="70", price_basis="ADJUSTED")
    future = FIXED_END + timedelta(days=1)
    while future.weekday() >= 5:
        future += timedelta(days=1)
    with Session(portfolio_api.get_engine()) as db, db.begin():
        db.add(PriceBar(
            instrument_id=inst, timeframe="1d", session_date=future,
            price_basis="RAW", open=Decimal("100"), high=Decimal("101"),
            low=Decimal("99"), close=Decimal("100"), volume=100, source="KIS",
            fetched_at=FIXED_NOW + timedelta(days=2), source_observed_at=None,
            is_final=False, quality_status="PARTIAL",
        ))
        filters = _raw_partial_filters(inst, FIXED_END)
        rows = db.execute(_snapshot_stmt(filters)).all()
        assert len(rows) == 60
        assert int(rows[0].snapshot_total) == 60

    data = client.get(path(tracked_id)).json()
    _assert_snapshot_invariants(data)
    assert data["stored_before_truncation"] == 60
    assert data["replay_input_rows"] == 60
    assert data["replay_input_start_date"] == matching[0].isoformat()
    assert data["replay_input_end_date"] == matching[-1].isoformat()


def test_direct_loader_empty_and_truncated(enabled, frozen_history_clock):
    inst, tracked_id = tracked(symbol="000020")
    empty = history._load_backtest_snapshot(UUID(str(tracked_id)))
    assert isinstance(empty, tuple)
    _, latest_allowed, bars, truncated, total = empty
    assert latest_allowed == FIXED_END
    assert bars == tuple()
    assert truncated is False
    assert total == 0

    days = _seed_count(inst, 130)
    loaded = history._load_backtest_snapshot(UUID(str(tracked_id)))
    assert isinstance(loaded, tuple)
    _, _, bars2, truncated2, total2 = loaded
    assert total2 == 130
    assert truncated2 is True
    assert len(bars2) == MAX_INPUT_BARS
    assert bars2[0].session_date == days[-MAX_INPUT_BARS]
    assert bars2[-1].session_date == days[-1]
    assert bars2[0].session_date < bars2[-1].session_date


def test_sig01_sig02_sig03_regressions(enabled, frozen_history_clock, monkeypatch):
    monkeypatch.setenv("FOLIOSENTRY_SIG01_REFERENCE_INDICATORS_ENABLED", "yes")
    monkeypatch.setenv("FOLIOSENTRY_SIG02_REFERENCE_ASSESSMENT_ENABLED", "yes")
    inst, tracked_id = tracked(symbol="000030")
    _seed_count(inst, 62)
    assert client.get(
        f"/api/v1/tracked/{tracked_id}/reference-history?days=90"
    ).status_code == 200
    ind = client.get(f"/api/v1/tracked/{tracked_id}/reference-indicators?days=90")
    assert ind.status_code == 200
    assert ind.json()["reference_only"] is True
    assert ind.json()["signal_eligible"] is False
    assess = client.get(f"/api/v1/tracked/{tracked_id}/reference-assessment")
    assert assess.status_code == 200
    assert assess.json()["trade_signal"] is None
    assert assess.json()["alert_allowed"] is False
    back = client.get(path(tracked_id))
    assert back.status_code == 200
    data = back.json()
    _assert_snapshot_invariants(data)
    assert data["policy_version"] == "SIG03D_REFERENCE_BACKTEST_API_V1"
    assert data["change_rate_unit"] == "FRACTION"
    for row in data["backtest"]["stats"]:
        for key in ("mean_return", "median_return", "directional_hit_rate"):
            value = row[key]
            assert value is None or isinstance(value, str)
            assert not isinstance(value, float)


def test_sqlite_must_not_claim_pg_concurrency_pass():
    """Documentation guard: this module is SQLite-only for count/filter cases."""
    assert "PostgreSQL concurrent" in (__doc__ or "")
    assert "Do NOT treat this SQLite file as PG concurrency PASS" in (__doc__ or "")
