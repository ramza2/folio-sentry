"""Owner-only SIG03D backtest research API — synthetic DB, no KIS/writes."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import portfolio_api, md07_reference_history as history
from app.main import app
from app.price_models import PriceBar
from app.md07_reference_history import READINESS_PRECOMPLETION as API_PRECOMPLETION
from app.reference_backtest_stats import (
    COMPLETED_CONTRADICTIONS,
    FORWARD_HORIZONS,
    MAX_INPUT_BARS,
    MIN_SAMPLE_THRESHOLD,
)

client = TestClient(app)

FIXED_NOW = datetime(2026, 11, 28, 3, 0, tzinfo=timezone.utc)
FIXED_END = date(2026, 11, 27)
FIXED_START = FIXED_END - timedelta(days=89)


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


def tracked():
    headers = {"Origin": "http://testserver",
               "X-CSRF-Token": client.get("/api/v1/auth/me").json()["csrf_token"]}
    inst = client.post("/api/v1/instruments", headers=headers, json={
        "market": "KR", "exchange_mic": "XKRX", "symbol": "000001",
        "name": "Synthetic backtest", "asset_type": "STOCK",
    })
    assert inst.status_code == 201
    row = client.post("/api/v1/tracked", headers=headers, json={
        "instrument_id": inst.json()["id"], "kind": "WATCH",
    })
    assert row.status_code == 201
    return UUID(inst.json()["id"]), row.json()["id"]


def path(id, *, include_evaluations: bool = False):
    base = f"/api/v1/tracked/{id}/reference-backtest"
    return base + ("?include_evaluations=true" if include_evaluations else "")


def _ending_weekdays(end: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return list(reversed(days))


def test_backtest_default_off_before_storage(monkeypatch):
    monkeypatch.delenv("FOLIOSENTRY_SIG03_REFERENCE_BACKTEST_ENABLED", raising=False)
    monkeypatch.setenv("FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED", "yes")
    monkeypatch.setattr(history, "get_engine", lambda: pytest.fail("must not access DB"))
    assert client.get("/api/v1/market-data/backtest-capabilities").json() == {
        "reference_backtest_enabled": False,
    }
    assert client.get(path(uuid4())).status_code == 503


def test_backtest_requires_md07_prerequisite(monkeypatch):
    monkeypatch.setenv("FOLIOSENTRY_SIG03_REFERENCE_BACKTEST_ENABLED", "yes")
    monkeypatch.delenv("FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED", raising=False)
    monkeypatch.setattr(history, "get_engine", lambda: pytest.fail("must not access DB"))
    assert client.get("/api/v1/market-data/backtest-capabilities").json() == {
        "reference_backtest_enabled": False,
    }
    assert client.get(path(uuid4())).status_code == 503


@pytest.mark.no_auto_login
def test_backtest_anonymous_denied(enabled):
    assert client.get("/api/v1/market-data/backtest-capabilities").status_code == 401
    assert client.get(path(uuid4())).status_code == 401


def test_backtest_scope_404_and_empty(enabled, frozen_history_clock):
    _, id = tracked()
    missing = client.get(path(uuid4()))
    assert missing.status_code == 404
    result = client.get(path(id))
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    data = result.json()
    assert data["tracked_id"] == id
    assert data["policy_version"] == "SIG03D_REFERENCE_BACKTEST_API_V1"
    assert data["reference_only"] is True
    assert data["trade_signal"] is None
    assert data["alert_allowed"] is False
    assert data["analysis_eligible"] is False
    assert data["signal_eligible"] is False
    assert data["replay_input_rows"] == 0
    assert data["input_truncated"] is False
    assert data["readiness"]["total_stored_count"] == 0
    assert data["readiness"]["valid_observation_count"] == 0
    assert data["readiness"]["actual_backtest_eligible_evaluation_points"] == 0
    assert data["backtest"]["successful_scored_cutoff_count"] == 0
    assert data["backtest"]["status"] == "REFERENCE_BACKTEST_STATS_OK"
    assert "EMPTY_INPUT" in data["backtest"]["findings"]
    assert "NO_SCORED_CUTOFFS" in data["backtest"]["findings"]
    assert COMPLETED_CONTRADICTIONS.isdisjoint(data["backtest"]["findings"])
    assert COMPLETED_CONTRADICTIONS.isdisjoint(data["backtest"]["blockers"])
    assert data["evaluations"] is None
    for row in data["backtest"]["stats"]:
        assert row["sample_status"] == "NO_SAMPLES"
        assert row["mean_return"] is None
        assert row["median_return"] is None
        assert row["directional_hit_rate"] is None
        assert row["sample_count"] == 0


def test_backtest_get_is_read_only_no_kis(enabled, frozen_history_clock, monkeypatch):
    inst, id = tracked()
    _seed_count(inst, 5)
    with Session(portfolio_api.get_engine()) as db:
        before = db.query(PriceBar).count()

    def ban_commit(self, *a, **k):
        raise AssertionError("SIG03D must not commit")

    def ban_delete(self, *a, **k):
        raise AssertionError("SIG03D must not delete")

    monkeypatch.setattr(Session, "commit", ban_commit)
    monkeypatch.setattr(Session, "delete", ban_delete)

    class BanKis:
        def __getattr__(self, item):
            raise AssertionError("SIG03D must not touch KIS")

    import sys
    monkeypatch.setitem(sys.modules, "app.kis_readonly", BanKis())
    monkeypatch.setitem(sys.modules, "app.kis_shared_state", BanKis())
    monkeypatch.setitem(sys.modules, "app.kis_current", BanKis())
    monkeypatch.setitem(sys.modules, "app.kis_first_probe", BanKis())

    result = client.get(path(id))
    assert result.status_code == 200
    with Session(portfolio_api.get_engine()) as db:
        assert db.query(PriceBar).count() == before


def _seed_count(inst, count: int, *, end: date = FIXED_END, close: str = "100"):
    days = _ending_weekdays(end, count)
    with Session(portfolio_api.get_engine()) as db, db.begin():
        for day in days:
            value = Decimal(close)
            db.add(PriceBar(
                instrument_id=inst, timeframe="1d", session_date=day,
                price_basis="RAW", open=value, high=value + 1, low=value - 1,
                close=value, volume=100, source="KIS",
                fetched_at=FIXED_NOW, source_observed_at=None, is_final=False,
                quality_status="PARTIAL",
            ))
    return days


@pytest.mark.parametrize("count,expect_scored", [(59, 0), (60, 1), (62, 3)])
def test_backtest_bar_counts(enabled, frozen_history_clock, count, expect_scored):
    inst, id = tracked()
    days = _seed_count(inst, count)
    data = client.get(path(id)).json()
    assert data["replay_input_rows"] == count
    assert data["input_truncated"] is False
    assert data["evaluation_window_start"] == FIXED_START.isoformat()
    assert data["evaluation_window_end"] == FIXED_END.isoformat()
    assert data["replay_input_start_date"] == days[0].isoformat()
    assert data["replay_input_end_date"] == days[-1].isoformat()
    assert data["readiness"]["total_stored_count"] == count
    # Flat series: scores MIXED once warm-up met; incomplete futures dominate.
    assert data["backtest"]["successful_scored_cutoff_count"] == expect_scored
    assert data["change_rate_unit"] == "FRACTION"
    assert data["min_sample_threshold"] == MIN_SAMPLE_THRESHOLD
    # All mean/hit null when samples incomplete-only or zero.
    for row in data["backtest"]["stats"]:
        if row["sample_count"] == 0:
            assert row["mean_return"] is None
            assert row["directional_hit_rate"] is None
            assert row["sample_status"] == "NO_SAMPLES"


def test_backtest_120_and_truncation(enabled, frozen_history_clock):
    inst, id = tracked()
    days_120 = _seed_count(inst, 120)
    data = client.get(path(id)).json()
    assert data["replay_input_rows"] == 120
    assert data["input_truncated"] is False
    assert data["stored_before_truncation"] == 120
    assert data["replay_input_start_date"] == days_120[0].isoformat()

    # Add one older bar → truncate to latest 120 with flag.
    older = days_120[0] - timedelta(days=1)
    while older.weekday() >= 5:
        older -= timedelta(days=1)
    with Session(portfolio_api.get_engine()) as db, db.begin():
        db.add(PriceBar(
            instrument_id=inst, timeframe="1d", session_date=older,
            price_basis="RAW", open=Decimal("90"), high=Decimal("91"),
            low=Decimal("89"), close=Decimal("90"), volume=100, source="KIS",
            fetched_at=FIXED_NOW, source_observed_at=None, is_final=False,
            quality_status="PARTIAL",
        ))
    trunc = client.get(path(id)).json()
    assert trunc["input_truncated"] is True
    assert trunc["replay_input_rows"] == MAX_INPUT_BARS
    assert trunc["stored_before_truncation"] == MAX_INPUT_BARS + 1
    assert trunc["readiness"]["total_stored_count"] == MAX_INPUT_BARS
    assert trunc["stored_before_truncation"] > trunc["replay_input_rows"]
    assert trunc["replay_input_start_date"] == days_120[0].isoformat()
    assert trunc["replay_input_end_date"] == days_120[-1].isoformat()
    assert trunc["evaluation_window_start"] == FIXED_START.isoformat()
    assert trunc["evaluation_window_end"] == FIXED_END.isoformat()


def test_backtest_decimal_ratio_and_evaluations(enabled, frozen_history_clock):
    inst, id = tracked()
    # Rising flat-volume series → MIXED or directional; ensure decimal strings.
    days = _ending_weekdays(FIXED_END, 62)
    with Session(portfolio_api.get_engine()) as db, db.begin():
        for i, day in enumerate(days):
            close = Decimal(100 + i)
            db.add(PriceBar(
                instrument_id=inst, timeframe="1d", session_date=day,
                price_basis="RAW", open=close, high=close + 1, low=close - 1,
                close=close, volume=100, source="KIS",
                fetched_at=FIXED_NOW, source_observed_at=None, is_final=False,
                quality_status="PARTIAL",
            ))
    plain = client.get(path(id)).json()
    assert plain["evaluations"] is None
    assert COMPLETED_CONTRADICTIONS.isdisjoint(plain["backtest"]["findings"])
    assert API_PRECOMPLETION.isdisjoint(plain["readiness"]["blockers"]) or (
        plain["readiness"]["status"] != "REFERENCE_DIAGNOSTIC_OK"
    )
    if plain["backtest"]["status"] == "REFERENCE_BACKTEST_STATS_OK":
        assert "HISTORICAL_EVALUATION_ENGINE_PENDING" not in plain["readiness"]["blockers"]

    with_eval = client.get(path(id, include_evaluations=True)).json()
    assert isinstance(with_eval["evaluations"], list)
    assert len(with_eval["evaluations"]) == with_eval["backtest"]["successful_scored_cutoff_count"]
    for item in with_eval["evaluations"]:
        assert set(item) == {"evaluation_date", "bias_status", "up_score", "down_score"}
        assert item["bias_status"] in {"UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED"}

    # Decimal serialization: non-null rates are strings, never floats.
    for row in with_eval["backtest"]["stats"]:
        for key in ("mean_return", "median_return", "directional_hit_rate"):
            value = row[key]
            assert value is None or isinstance(value, str)
            assert not isinstance(value, float)
            if isinstance(value, str):
                Decimal(value)  # reject non-decimal garbage


def test_backtest_low_sample_status_triad(enabled, frozen_history_clock):
    """Ensure sample_status triad appears for ALL_SCORED groups across horizons."""
    inst, id = tracked()
    _seed_count(inst, 62)
    data = client.get(path(id)).json()
    statuses = {row["sample_status"] for row in data["backtest"]["stats"]}
    assert statuses <= {"NO_SAMPLES", "LOW_SAMPLE", "THRESHOLD_MET"}
    for row in data["backtest"]["stats"]:
        assert row["low_sample"] is (row["sample_status"] == "LOW_SAMPLE")
        if row["sample_status"] == "NO_SAMPLES":
            assert row["sample_count"] == 0
            assert row["mean_return"] is None
        elif row["sample_status"] == "LOW_SAMPLE":
            assert 0 < row["sample_count"] < MIN_SAMPLE_THRESHOLD
        else:
            assert row["sample_count"] >= MIN_SAMPLE_THRESHOLD
    assert len(data["backtest"]["stats"]) == len(FORWARD_HORIZONS) * 4


def test_sig01_sig02_unaffected(enabled, frozen_history_clock, monkeypatch):
    monkeypatch.setenv("FOLIOSENTRY_SIG01_REFERENCE_INDICATORS_ENABLED", "yes")
    monkeypatch.setenv("FOLIOSENTRY_SIG02_REFERENCE_ASSESSMENT_ENABLED", "yes")
    inst, id = tracked()
    _seed_count(inst, 62)
    hist = client.get(f"/api/v1/tracked/{id}/reference-history?days=90")
    assert hist.status_code == 200
    assert hist.json()["days"] == 90
    ind = client.get(f"/api/v1/tracked/{id}/reference-indicators?days=30")
    assert ind.status_code == 200
    assert ind.json()["history"]["days"] == 30
    assess = client.get(f"/api/v1/tracked/{id}/reference-assessment")
    assert assess.status_code == 200
    assert assess.json()["policy_version"] == "SIG02A_REFERENCE_V1"
    back = client.get(path(id))
    assert back.status_code == 200
    assert back.json()["policy_version"] == "SIG03D_REFERENCE_BACKTEST_API_V1"


def test_completed_ok_strips_precompletion_from_readiness_and_backtest(
        enabled, frozen_history_clock):
    inst, id = tracked()
    _seed_count(inst, 60)
    data = client.get(path(id)).json()
    assert data["backtest"]["status"] == "REFERENCE_BACKTEST_STATS_OK"
    assert data["readiness"]["status"] == "REFERENCE_DIAGNOSTIC_OK"
    deny = COMPLETED_CONTRADICTIONS | API_PRECOMPLETION
    assert deny.isdisjoint(data["backtest"]["findings"])
    assert deny.isdisjoint(data["backtest"]["blockers"])
    assert deny.isdisjoint(data["readiness"]["findings"])
    assert deny.isdisjoint(data["readiness"]["blockers"])
    # Quality/safety blockers remain.
    assert "REFERENCE_ONLY" in data["backtest"]["blockers"]
    assert "BACKTEST_PERMISSION_NOT_GRANTED" in data["readiness"]["blockers"]
    assert data["readiness"]["total_stored_count"] == data["replay_input_rows"]
    assert data["stored_before_truncation"] == data["replay_input_rows"]


def test_invalid_series_keeps_forward_defer_markers(enabled, frozen_history_clock):
    inst, id = tracked()
    _seed_count(inst, 5)
    sunday = FIXED_END
    while sunday.weekday() != 6:
        sunday -= timedelta(days=1)
    with Session(portfolio_api.get_engine()) as db, db.begin():
        db.add(PriceBar(
            instrument_id=inst, timeframe="1d", session_date=sunday,
            price_basis="RAW", open=Decimal("100"), high=Decimal("101"),
            low=Decimal("99"), close=Decimal("100"), volume=100, source="KIS",
            fetched_at=FIXED_NOW, source_observed_at=None, is_final=False,
            quality_status="PARTIAL",
        ))
    data = client.get(path(id)).json()
    assert data["backtest"]["status"] == "INVALID_SERIES"
    assert data["readiness"]["status"] == "INVALID_SERIES"
    assert "FORWARD_RETURNS_DEFERRED_TO_SIG03C" in data["backtest"]["findings"]
    assert "FORWARD_RETURNS_NOT_COMPUTED" in data["backtest"]["blockers"]
    assert data["backtest"]["successful_scored_cutoff_count"] == 0
    assert data["readiness"]["total_stored_count"] == data["replay_input_rows"]
