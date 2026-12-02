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
    MIN_OBSERVATIONS,
    QUALITY_BLOCKERS,
    diagnose_reference_data_readiness,
)
from app.reference_strategy import MAX_CALENDAR_LAG, MIN_ROWS

# Fixed synthetic clock — never datetime.now().
FIXED_FETCH = datetime(2026, 12, 1, 22, 0, 2, tzinfo=timezone.utc)
SAMSUNG = InstrumentIdentity("KR", "XKRX", "005930", "KRW")
APPLE = InstrumentIdentity("US", "XNAS", "AAPL", "USD")
LATEST_SESSION = date(2026, 11, 30)
LATEST_ALLOWED = date(2026, 11, 30)
WINDOW_START = LATEST_ALLOWED - timedelta(days=89)  # 90-calendar-day window


def _ending_weekdays(end: date, count: int) -> list[date]:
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


def _series(count: int, *, end: date = LATEST_SESSION, close: str = "100",
            volume: int = 100) -> list[UnverifiedPriceBar]:
    return [_bar(day, close=close, volume=volume) for day in _ending_weekdays(end, count)]


def _diagnose(rows, identity, **kwargs):
    result = diagnose_reference_data_readiness(
        rows,
        identity=identity,
        latest_allowed_date=kwargs.get("latest_allowed_date", LATEST_ALLOWED),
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
    assert result.instrument_identity_verified is False
    assert result.quality_status == "PARTIAL"
    assert result.is_final is False
    assert result.source_observed_at is None
    assert set(QUALITY_BLOCKERS) <= set(result.blockers)
    assert "INSTRUMENT_SCOPE_UNVERIFIED" in result.blockers
    assert "INSTRUMENT_SCOPE_CALLER_RESPONSIBILITY" in result.findings
    assert "CALENDAR_COMPLETENESS_UNVERIFIED" in result.findings
    assert "CORPORATE_ACTIONS_UNVERIFIED" in result.findings
    assert "RAW_PARTIAL_NONFINAL_ONLY" in result.findings
    assert result.actual_backtest_eligible_evaluation_points == 0
    assert result.actual_forward_return_sample_counts == {h: 0 for h in FORWARD_HORIZONS}
    return result


def test_sig02_constants_aligned():
    assert MIN_OBSERVATIONS == MIN_ROWS == 60
    assert MAX_CALENDAR_LAG == 5


def test_samsung_60_stored_59_in_window_via_window_exclusion():
    """Samsung-like 005930: 60 stored, one normal bar outside 90d window → 59."""
    in_window = _ending_weekdays(LATEST_SESSION, 59)
    assert in_window[0] >= WINDOW_START
    old = WINDOW_START - timedelta(days=1)
    while old.weekday() >= 5:
        old -= timedelta(days=1)
    rows = [_bar(old)] + [_bar(day) for day in in_window]
    result = _diagnose(rows, SAMSUNG)
    assert result.total_stored_count == 60
    assert result.valid_observation_count == 59
    assert result.out_of_window_excluded_count == 1
    assert "OUT_OF_WINDOW_EXCLUDED" in result.findings
    assert "ABNORMAL_OHLCV" not in result.findings
    assert result.status == "INSUFFICIENT_DATA"
    assert result.min_observations_met is False
    assert result.theoretical_evaluation_point_upper_bound == 0
    assert result.requested_window_start == WINDOW_START
    assert result.requested_window_end == LATEST_ALLOWED
    assert result.observation_span_start == in_window[0]
    assert result.observation_span_end == in_window[-1]


def test_abnormal_ohlcv_is_structural_invalid_even_with_enough_normals():
    rows = _series(62)
    rows[10] = replace(
        rows[10],
        high=rows[10].close - Decimal("1"),
        low=rows[10].close - Decimal("2"),
    )
    result = _diagnose(rows, SAMSUNG)
    assert result.total_stored_count == 62
    assert result.valid_observation_count == 61
    assert result.status == "INVALID_SERIES"
    assert "ABNORMAL_OHLCV" in result.findings
    assert "SERIES_STRUCTURAL_INVALID" in result.blockers
    assert result.theoretical_evaluation_point_upper_bound == 2  # 61 - 60 + 1
    assert result.actual_backtest_eligible_evaluation_points == 0


def test_apple_62_stored_62_valid_diagnostic_ok():
    """Apple-like AAPL: 62/62 structurally OK; samples remain theoretical only."""
    rows = _series(62)
    result = _diagnose(rows, APPLE)
    assert result.total_stored_count == 62
    assert result.valid_observation_count == 62
    assert result.out_of_window_excluded_count == 0
    assert result.status == "REFERENCE_DIAGNOSTIC_OK"
    assert result.indicators_computable is True
    assert result.theoretical_evaluation_point_upper_bound == 3
    assert result.theoretical_forward_return_sample_upper_bounds == {
        1: 2, 5: 0, 10: 0, 20: 0,
    }
    assert "BACKTEST_PERMISSION_NOT_GRANTED" in result.blockers
    assert "HISTORICAL_EVALUATION_ENGINE_PENDING" in result.blockers
    assert result.requested_window_start == WINDOW_START
    assert result.requested_window_end == LATEST_ALLOWED
    assert result.observation_span_start == rows[0].session_date
    assert result.observation_span_end == rows[-1].session_date


def test_exact_60_valid_theoretical_one_eval_zero_forward():
    rows = _series(60)
    result = _diagnose(rows, SAMSUNG)
    assert (result.total_stored_count, result.valid_observation_count) == (60, 60)
    assert result.status == "REFERENCE_DIAGNOSTIC_OK"
    assert result.theoretical_evaluation_point_upper_bound == 1
    assert result.theoretical_forward_return_sample_upper_bounds == {
        h: 0 for h in FORWARD_HORIZONS
    }


def test_forward_return_theoretical_upper_bounds_scale():
    rows = _series(64)
    result = _diagnose(rows, APPLE)
    assert result.valid_observation_count == 64
    assert result.theoretical_evaluation_point_upper_bound == 5
    assert result.theoretical_forward_return_sample_upper_bounds == {
        1: 4, 5: 0, 10: 0, 20: 0,
    }


def test_stale_lag_blocks_actual_samples():
    rows = _series(62)
    latest = rows[-1].session_date + timedelta(days=MAX_CALENDAR_LAG + 1)
    result = _diagnose(rows, APPLE, latest_allowed_date=latest)
    assert result.status == "STALE_REFERENCE"
    assert result.calendar_lag_days == MAX_CALENDAR_LAG + 1
    assert "REFERENCE_CALENDAR_LAG_EXCEEDED" in result.blockers
    # Sliding the cutoff forward can drop early bars from the requested window.
    assert result.valid_observation_count >= MIN_OBSERVATIONS
    assert result.theoretical_evaluation_point_upper_bound == (
        result.valid_observation_count - MIN_OBSERVATIONS + 1
    )
    assert result.actual_backtest_eligible_evaluation_points == 0


def test_true_reverse_order_invalid_series():
    rows = _series(62)
    # Swap last two session dates: later date appears before earlier date.
    earlier, later = rows[-2].session_date, rows[-1].session_date
    rows[-2] = replace(rows[-2], session_date=later)
    rows[-1] = replace(rows[-1], session_date=earlier)
    result = _diagnose(rows, APPLE)
    assert result.status == "INVALID_SERIES"
    assert "REVERSE_SESSION_ORDER" in result.findings
    assert "DUPLICATE_SESSION" not in result.findings
    assert result.valid_observation_count == 61  # earlier-at-end rejected
    assert result.actual_backtest_eligible_evaluation_points == 0


def test_duplicate_with_at_least_60_normals_invalid_series():
    rows = _series(62)
    rows = rows + [replace(rows[-1])]
    result = _diagnose(rows, APPLE)
    assert result.total_stored_count == 63
    assert result.valid_observation_count == 62
    assert result.status == "INVALID_SERIES"
    assert "DUPLICATE_SESSION" in result.findings
    assert result.theoretical_evaluation_point_upper_bound == 3
    assert result.actual_backtest_eligible_evaluation_points == 0


def test_invalid_plus_at_least_60_normals_invalid_series():
    rows = _series(62)
    rows[-1] = replace(rows[-1], is_final=True)  # type: ignore[arg-type]
    result = _diagnose(rows, SAMSUNG)
    assert result.valid_observation_count == 61
    assert result.status == "INVALID_SERIES"
    assert "REFERENCE_CONTRACT_VIOLATION" in result.findings
    assert result.actual_backtest_eligible_evaluation_points == 0


def test_future_trading_day_structural_invalid():
    rows = _series(60) + [_bar(LATEST_ALLOWED + timedelta(days=1))]
    result = _diagnose(rows, SAMSUNG)
    assert result.valid_observation_count == 60
    assert result.status == "INVALID_SERIES"
    assert "FUTURE_TRADING_DAY" in result.findings


def test_weekend_structural_invalid():
    rows = _series(60) + [_bar(date(2026, 11, 28))]  # Saturday
    result = _diagnose(rows, SAMSUNG)
    assert result.status == "INVALID_SERIES"
    assert "WEEKEND_SESSION" in result.findings


def test_non_raw_basis_structural_invalid():
    rows = _series(62)
    rows[-1] = replace(rows[-1], price_basis="ADJUSTED")
    result = _diagnose(rows, APPLE)
    assert result.valid_observation_count == 61
    assert result.status == "INVALID_SERIES"
    assert "NON_RAW_PRICE_BASIS" in result.findings


def test_zero_volume_indicator_noncomputable():
    rows = _series(62, volume=0)
    result = _diagnose(rows, APPLE)
    assert result.valid_observation_count == 62
    assert result.status == "INSUFFICIENT_DATA"
    assert result.indicators_computable is False
    assert "INDICATOR_NONCOMPUTABLE" in result.findings
    assert "INDICATOR_INPUT_INSUFFICIENT" in result.blockers
    assert result.theoretical_evaluation_point_upper_bound == 3
    assert result.actual_backtest_eligible_evaluation_points == 0


def test_weekday_gap_marks_calendar_unverified_not_holiday_complete():
    days = _ending_weekdays(LATEST_SESSION, 60)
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


def test_outside_window_distinguished_from_structural_error():
    old = _weekdays(date(2026, 6, 1), 5)
    recent = _ending_weekdays(LATEST_SESSION, 60)
    rows = [_bar(day) for day in old + recent]
    result = _diagnose(rows, SAMSUNG)
    assert result.total_stored_count == 65
    assert result.valid_observation_count == 60
    assert result.out_of_window_excluded_count == 5
    assert result.status == "REFERENCE_DIAGNOSTIC_OK"
    assert "OUT_OF_WINDOW_EXCLUDED" in result.findings
    assert result.status != "INVALID_SERIES"


def test_requested_window_vs_observation_span():
    rows = _series(40)
    result = _diagnose(rows, APPLE)
    assert result.requested_window_start == WINDOW_START
    assert result.requested_window_end == LATEST_ALLOWED
    assert result.observation_span_start == rows[0].session_date
    assert result.observation_span_end == rows[-1].session_date
    assert result.observation_span_start > result.requested_window_start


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
    assert result.theoretical_evaluation_point_upper_bound == 0
    assert result.actual_backtest_eligible_evaluation_points == 0
