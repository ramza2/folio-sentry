"""Fixed-clock synthetic SIG03A tests. No KIS, DB, clock, or alert side effects."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.market_data import InstrumentIdentity
from app.price_quality import UnverifiedPriceBar
from app.reference_data_readiness import (
    FORWARD_HORIZONS,
    MAX_CALENDAR_LAG,
    MIN_OBSERVATIONS,
    QUALITY_BLOCKERS,
    diagnose_reference_data_readiness,
)

# Fixed synthetic clock — never datetime.now().
FIXED_FETCH = datetime(2026, 12, 1, 22, 0, 2, tzinfo=timezone.utc)
SAMSUNG = InstrumentIdentity("KR", "XKRX", "005930", "KRW")
APPLE = InstrumentIdentity("US", "XNAS", "AAPL", "USD")
# First live collection latest session evidence (both markets).
LATEST_SESSION = date(2026, 11, 30)
LATEST_ALLOWED = date(2026, 11, 30)


def _ending_weekdays(end: date, count: int) -> list[date]:
    """Build `count` weekdays ending on `end` (inclusive when end is a weekday)."""
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return list(reversed(days))


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = start
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _bar(day: date, close: str = "100", *, basis: str = "RAW", volume: int = 100,
         high: Decimal | None = None, low: Decimal | None = None) -> UnverifiedPriceBar:
    value = Decimal(close)
    return UnverifiedPriceBar(
        session_date=day,
        price_basis=basis,  # type: ignore[arg-type]
        open=value,
        high=high if high is not None else value + Decimal("1"),
        low=low if low is not None else value - Decimal("1"),
        close=value,
        volume=volume,
        fetched_at=FIXED_FETCH,
    )


def _series(count: int, *, end: date = LATEST_SESSION, close: str = "100") -> list[UnverifiedPriceBar]:
    return [_bar(day, close=close) for day in _ending_weekdays(end, count)]


def _diagnose(rows, identity, **kwargs):
    result = diagnose_reference_data_readiness(
        rows,
        identity=identity,
        latest_allowed_date=kwargs.get("latest_allowed_date", LATEST_ALLOWED),
        expected_price_basis=kwargs.get("expected_price_basis", "RAW"),
    )
    assert result.reference_only is True
    assert result.analysis_eligible is False
    assert result.signal_eligible is False
    assert result.trade_signal is None
    assert result.alert_allowed is False
    assert result.coverage_verified is False
    assert result.calendar_completeness_verified is False
    assert result.finality_verified is False
    assert result.corporate_actions_verified is False
    assert result.quality_status == "PARTIAL"
    assert result.is_final is False
    assert result.source_observed_at is None
    assert set(QUALITY_BLOCKERS) <= set(result.blockers)
    assert "CALENDAR_COMPLETENESS_UNVERIFIED" in result.findings
    assert "CORPORATE_ACTIONS_UNVERIFIED" in result.findings
    assert "RAW_PARTIAL_NONFINAL_ONLY" in result.findings
    return result


def test_samsung_60_stored_59_valid_insufficient():
    """Samsung-like 005930: 60 stored, one abnormal OHLCV → 59 valid."""
    rows = _series(60)
    # Corrupt one mid-window bar: high below close.
    rows[10] = replace(
        rows[10],
        high=rows[10].close - Decimal("1"),
        low=rows[10].close - Decimal("2"),
    )
    result = _diagnose(rows, SAMSUNG)
    assert result.total_stored_count == 60
    assert result.valid_observation_count == 59
    assert result.status == "INSUFFICIENT_DATA"
    assert result.min_observations_met is False
    assert result.indicator_warmup_met is False
    assert result.backtest_eligible_evaluation_points == 0
    assert result.forward_return_sample_counts == {h: 0 for h in FORWARD_HORIZONS}
    assert "ABNORMAL_OHLCV" in result.findings
    assert "INDICATOR_INPUT_INSUFFICIENT" in result.blockers


def test_apple_62_stored_62_valid_diagnostic_ok():
    """Apple-like AAPL: 62/62 structurally OK for reference diagnosis only."""
    rows = _series(62)
    result = _diagnose(rows, APPLE)
    assert result.total_stored_count == 62
    assert result.valid_observation_count == 62
    assert result.status == "REFERENCE_DIAGNOSTIC_OK"
    assert result.min_observations_met is True
    assert result.indicator_warmup_met is True
    assert result.latest_session_date == rows[-1].session_date
    assert result.calendar_lag_days == (LATEST_ALLOWED - rows[-1].session_date).days
    assert result.backtest_eligible_evaluation_points == 3  # 62 - 60 + 1
    assert result.forward_return_sample_counts == {
        1: 2,
        5: 0,
        10: 0,
        20: 0,
    }
    assert "BACKTEST_PERMISSION_NOT_GRANTED" in result.blockers


def test_exact_60_valid_has_one_eval_point_zero_forward():
    rows = _series(60)
    result = _diagnose(rows, SAMSUNG)
    assert (result.total_stored_count, result.valid_observation_count) == (60, 60)
    assert result.status == "REFERENCE_DIAGNOSTIC_OK"
    assert result.backtest_eligible_evaluation_points == 1
    assert result.forward_return_sample_counts == {h: 0 for h in FORWARD_HORIZONS}


def test_forward_return_sample_counts_scale():
    # Max weekdays inside the 90-calendar-day window ending 2026-11-30 is 64.
    rows = _series(64)
    result = _diagnose(rows, APPLE)
    assert result.total_stored_count == result.valid_observation_count == 64
    assert result.backtest_eligible_evaluation_points == 5
    assert result.forward_return_sample_counts == {
        1: 4,
        5: 0,
        10: 0,
        20: 0,
    }


def test_stale_lag_blocks_without_scores_permission():
    rows = _series(62)
    latest = rows[-1].session_date + timedelta(days=MAX_CALENDAR_LAG + 1)
    result = _diagnose(rows, APPLE, latest_allowed_date=latest)
    assert result.status == "STALE_REFERENCE"
    assert result.calendar_lag_days == MAX_CALENDAR_LAG + 1
    assert "REFERENCE_CALENDAR_LAG_EXCEEDED" in result.blockers
    assert result.alert_allowed is False


def test_duplicate_and_reverse_order_findings():
    rows = _series(60)
    dup = rows + [rows[-1]]
    r1 = _diagnose(dup, SAMSUNG)
    assert r1.total_stored_count == 61
    assert r1.valid_observation_count == 60
    assert "DUPLICATE_OR_REVERSE_ORDER" in r1.findings

    # Exact duplicate of the prior kept session (weekday) → order finding, not weekend.
    reversed_tail = rows[:-1] + [_bar(rows[-2].session_date)]
    r2 = _diagnose(reversed_tail, SAMSUNG)
    assert "DUPLICATE_OR_REVERSE_ORDER" in r2.findings
    assert r2.valid_observation_count == 59


def test_future_trading_day_and_weekend_excluded():
    rows = _series(60)
    future = _bar(LATEST_ALLOWED + timedelta(days=1))
    weekend = _bar(date(2026, 11, 28))  # Saturday
    result = _diagnose(rows + [future, weekend], SAMSUNG)
    assert result.total_stored_count == 62
    assert result.valid_observation_count == 60
    assert "FUTURE_TRADING_DAY" in result.findings
    assert "WEEKEND_SESSION" in result.findings


def test_currency_market_basis_mismatch():
    rows = _series(60)
    rows[-1] = replace(rows[-1], price_basis="ADJUSTED")
    result = _diagnose(rows, SAMSUNG, expected_price_basis="RAW")
    assert result.valid_observation_count == 59
    assert "CURRENCY_MARKET_BASIS_MISMATCH" in result.findings
    bad_basis = [_bar(day, basis="ADJUSTED") for day in _ending_weekdays(LATEST_SESSION, 62)]
    apple = _diagnose(bad_basis, APPLE, expected_price_basis="RAW")
    assert apple.valid_observation_count == 0
    assert apple.status == "INSUFFICIENT_DATA"


def test_weekday_gap_marks_calendar_unverified_not_holiday_complete():
    days = _ending_weekdays(LATEST_SESSION, 60)
    # Drop one interior weekday so consecutive observations skip a Mon–Fri.
    del days[20]
    days.append(days[-1] + timedelta(days=1))
    while days[-1].weekday() >= 5:
        days[-1] += timedelta(days=1)
    rows = [_bar(day) for day in days]
    allowed = rows[-1].session_date
    result = _diagnose(rows, SAMSUNG, latest_allowed_date=allowed)
    assert result.valid_observation_count == 60
    assert "WEEKDAY_GAP_CALENDAR_UNVERIFIED" in result.findings
    assert result.calendar_completeness_verified is False
    assert result.coverage_verified is False


def test_outside_analysis_window_counts_stored_only():
    old = _weekdays(date(2026, 6, 1), 5)
    recent = _ending_weekdays(LATEST_SESSION, 60)
    rows = [_bar(day) for day in old + recent]
    result = _diagnose(rows, SAMSUNG)
    assert result.total_stored_count == 65
    assert result.valid_observation_count == 60
    assert result.status == "REFERENCE_DIAGNOSTIC_OK"


def test_reference_contract_violation_partial_final():
    rows = _series(60)
    rows[-1] = replace(rows[-1], is_final=True)  # type: ignore[arg-type]
    result = _diagnose(rows, SAMSUNG)
    assert result.valid_observation_count == 59
    assert "REFERENCE_CONTRACT_VIOLATION" in result.findings


def test_analysis_gate_cannot_authorize(monkeypatch):
    import app.reference_data_readiness as readiness

    monkeypatch.setattr(readiness, "analysis_eligible", lambda **_: True)
    with pytest.raises(readiness.ReadinessError, match="SIG03_ANALYSIS_GATE_BROKEN"):
        diagnose_reference_data_readiness(
            _series(62), identity=APPLE, latest_allowed_date=LATEST_ALLOWED,
        )


@pytest.mark.parametrize("n", [0, 1, 20, 59])
def test_warmup_boundary_insufficient(n):
    result = _diagnose(_series(n), APPLE)
    assert result.valid_observation_count == n
    assert result.status == "INSUFFICIENT_DATA"
    assert result.backtest_eligible_evaluation_points == 0
