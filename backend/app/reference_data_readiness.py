"""SIG03A: offline reference data-quality / analysis-readiness diagnosis.

Counts stored bars versus structurally valid observations inside a bounded
analysis window. Structural defects prefer INVALID_SERIES with actual
backtest sample sizes forced to zero; observation-count formulas are only
theoretical upper bounds. Never promotes finality, never authorizes trade
signals or alerts, and never touches DB/network/KIS.

UnverifiedPriceBar carries no instrument/currency identity. Same-instrument
scope is the caller's responsibility; this module never marks identity verified.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, Mapping, Sequence

from app.market_data import InstrumentIdentity
from app.price_quality import (
    DECIMAL_LIMIT,
    VOLUME_LIMIT,
    UnverifiedPriceBar,
    analysis_eligible,
)
from app.reference_indicators import IndicatorError, calculate_reference_indicators
from app.reference_strategy import MAX_CALENDAR_LAG, MIN_ROWS

POLICY_VERSION = "SIG03A_REFERENCE_V1"
MIN_OBSERVATIONS = MIN_ROWS  # SIG02A floor
INDICATOR_WARMUP_ROWS = MIN_ROWS  # SMA60 / SIG02 required warm-up
MAX_CALENDAR_DAYS = 90
FORWARD_HORIZONS = (1, 5, 10, 20)

# Re-export aligned SIG02A lag constant for tests/docs.
assert MAX_CALENDAR_LAG == 5

Status = Literal[
    "REFERENCE_DIAGNOSTIC_OK",
    "INSUFFICIENT_DATA",
    "STALE_REFERENCE",
    "INVALID_SERIES",
]

QUALITY_BLOCKERS = (
    "REFERENCE_ONLY",
    "FINALITY_UNVERIFIED",
    "SESSION_COVERAGE_UNVERIFIED",
    "CORPORATE_ACTIONS_UNVERIFIED",
    "CALENDAR_COMPLETENESS_UNVERIFIED",
    "SIGNAL_POLICY_NOT_APPROVED",
    "ANALYSIS_ELIGIBILITY_BLOCKED",
    "INSTRUMENT_SCOPE_UNVERIFIED",
)


class ReadinessError(ValueError):
    """Fixed error code only; never includes prices or private values."""


@dataclass(frozen=True)
class ReferenceDataReadiness:
    """Structural diagnosis only — never a trading or alert authorization."""

    status: Status
    total_stored_count: int
    valid_observation_count: int
    out_of_window_excluded_count: int
    requested_window_start: date
    requested_window_end: date
    observation_span_start: date | None
    observation_span_end: date | None
    latest_session_date: date | None
    latest_allowed_date: date
    calendar_lag_days: int | None
    indicator_warmup_met: bool
    min_observations_met: bool
    indicators_computable: bool
    # Observation-count formulas only — not permission, not usable samples.
    theoretical_evaluation_point_upper_bound: int
    theoretical_forward_return_sample_upper_bounds: Mapping[int, int]
    # Actual usable research samples after structural/indicator gates.
    actual_backtest_eligible_evaluation_points: int
    actual_forward_return_sample_counts: Mapping[int, int]
    findings: tuple[str, ...]
    blockers: tuple[str, ...]
    policy_version: Literal["SIG03A_REFERENCE_V1"] = POLICY_VERSION
    reference_only: Literal[True] = True
    analysis_eligible: Literal[False] = False
    signal_eligible: Literal[False] = False
    trade_signal: None = None
    alert_allowed: Literal[False] = False
    coverage_verified: Literal[False] = False
    calendar_completeness_verified: Literal[False] = False
    finality_verified: Literal[False] = False
    corporate_actions_verified: Literal[False] = False
    instrument_identity_verified: Literal[False] = False
    quality_status: Literal["PARTIAL"] = "PARTIAL"
    is_final: Literal[False] = False
    source_observed_at: None = None


def _window_start(latest_allowed_date: date) -> date:
    return latest_allowed_date - timedelta(days=MAX_CALENDAR_DAYS - 1)


def _ohlcv_ok(bar: UnverifiedPriceBar) -> bool:
    prices = (bar.open, bar.high, bar.low, bar.close)
    if any(
        type(p) is not Decimal
        or not p.is_finite()
        or not 0 < p < DECIMAL_LIMIT
        or p.as_tuple().exponent < -8
        for p in prices
    ):
        return False
    if bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close):
        return False
    if type(bar.volume) is not int or not 0 <= bar.volume < VOLUME_LIMIT:
        return False
    return True


def _reference_contract_ok(bar: UnverifiedPriceBar) -> bool:
    return (
        isinstance(bar, UnverifiedPriceBar)
        and bar.source == "KIS"
        and bar.timeframe == "1d"
        and bar.quality_status == "PARTIAL"
        and bar.is_final is False
        and bar.source_observed_at is None
    )


def _weekday_gap_codes(dates: Sequence[date]) -> tuple[str, ...]:
    """Detect missing Mon–Fri between observations; never claim holiday proof."""
    if len(dates) < 2:
        return ()
    for previous, current in zip(dates, dates[1:]):
        cursor = previous + timedelta(days=1)
        while cursor < current:
            if cursor.weekday() < 5:
                return ("WEEKDAY_GAP_CALENDAR_UNVERIFIED",)
            cursor += timedelta(days=1)
    return ()


def _theoretical_counts(valid_n: int) -> tuple[int, dict[int, int]]:
    """Observation-only upper bounds; not usable backtest permission."""
    eligible = max(0, valid_n - INDICATOR_WARMUP_ROWS + 1)
    forward = {horizon: max(0, eligible - horizon) for horizon in FORWARD_HORIZONS}
    return eligible, forward


def _sig02_indicators_computable(
    valid: Sequence[UnverifiedPriceBar], *, latest_allowed_date: date,
) -> bool:
    """Mirror SIG02A required latest fields (incl. defined volume ratio)."""
    if len(valid) < MIN_ROWS:
        return False
    try:
        series = calculate_reference_indicators(
            tuple(valid), latest_allowed_date=latest_allowed_date,
        )
    except IndicatorError:
        return False
    point = series.latest
    if point is None:
        return False
    required = (
        point.sma5, point.sma20, point.sma60, point.rsi14, point.macd_histogram,
        point.bollinger_middle20, point.bollinger_upper20, point.bollinger_lower20,
        point.volume_ratio20, point.sma5_20_cross,
    )
    return all(value is not None for value in required)


def _unique(codes: Sequence[str]) -> tuple[str, ...]:
    ordered: list[str] = []
    for code in codes:
        if code not in ordered:
            ordered.append(code)
    return tuple(ordered)


def diagnose_reference_data_readiness(
    bars: Sequence[UnverifiedPriceBar],
    *,
    identity: InstrumentIdentity,
    latest_allowed_date: date,
) -> ReferenceDataReadiness:
    """Diagnose stored vs valid in-window observations for reference research.

    RAW-only. Out-of-window structurally OK bars are counted separately from
    structural errors. Structural errors prefer INVALID_SERIES and force
    actual backtest sample sizes to zero while preserving valid-count and
    theoretical observation upper bounds. Holidays are never asserted.
    """
    if not isinstance(identity, InstrumentIdentity):
        raise ReadinessError("SIG03_IDENTITY_INVALID")
    if type(latest_allowed_date) is not date:
        raise ReadinessError("SIG03_LATEST_ALLOWED_INVALID")
    # Keep the hard MD-03 gate in the diagnostic path so a future policy
    # change cannot silently authorize analysis from this module alone.
    if analysis_eligible(
        quality_status="PARTIAL", is_final=False, source_observed_at=None,
    ):
        raise ReadinessError("SIG03_ANALYSIS_GATE_BROKEN")

    rows = tuple(bars)
    total_stored = len(rows)
    requested_start = _window_start(latest_allowed_date)
    requested_end = latest_allowed_date
    findings: list[str] = []
    valid: list[UnverifiedPriceBar] = []
    seen_dates: set[date] = set()
    previous_date: date | None = None
    out_of_window = 0
    structural = False

    # Caller-supplied identity cannot be proven against UnverifiedPriceBar.
    findings.append("INSTRUMENT_SCOPE_CALLER_RESPONSIBILITY")

    for bar in rows:
        if not _reference_contract_ok(bar):
            findings.append("REFERENCE_CONTRACT_VIOLATION")
            structural = True
            continue
        day = bar.session_date
        if type(day) is not date:
            findings.append("SESSION_DATE_INVALID")
            structural = True
            continue
        if day > latest_allowed_date:
            findings.append("FUTURE_TRADING_DAY")
            structural = True
            continue
        if day.weekday() >= 5:
            findings.append("WEEKEND_SESSION")
            structural = True
            continue
        if not _ohlcv_ok(bar):
            findings.append("ABNORMAL_OHLCV")
            structural = True
            continue
        # RAW-only reference policy; ADJUSTED is a structural defect here.
        if bar.price_basis != "RAW":
            findings.append("NON_RAW_PRICE_BASIS")
            structural = True
            continue
        if day in seen_dates:
            findings.append("DUPLICATE_SESSION")
            structural = True
            continue
        if previous_date is not None and day < previous_date:
            findings.append("REVERSE_SESSION_ORDER")
            structural = True
            continue
        if day < requested_start:
            # Structurally OK but outside the requested analysis window.
            out_of_window += 1
            findings.append("OUT_OF_WINDOW_EXCLUDED")
            previous_date = day
            seen_dates.add(day)
            continue
        seen_dates.add(day)
        previous_date = day
        valid.append(bar)

    ordered_findings = list(_unique(findings))
    valid_dates = tuple(bar.session_date for bar in valid)
    for code in _weekday_gap_codes(valid_dates):
        if code not in ordered_findings:
            ordered_findings.append(code)
    for code in (
        "CALENDAR_COMPLETENESS_UNVERIFIED",
        "CORPORATE_ACTIONS_UNVERIFIED",
        "RAW_PARTIAL_NONFINAL_ONLY",
    ):
        if code not in ordered_findings:
            ordered_findings.append(code)

    valid_n = len(valid)
    latest_session = valid[-1].session_date if valid else None
    lag = (
        (latest_allowed_date - latest_session).days
        if latest_session is not None else None
    )
    min_met = valid_n >= MIN_OBSERVATIONS
    warmup_met = valid_n >= INDICATOR_WARMUP_ROWS
    theoretical_eval, theoretical_forward = _theoretical_counts(valid_n)
    indicators_ok = _sig02_indicators_computable(
        valid, latest_allowed_date=latest_allowed_date,
    )
    if not indicators_ok and min_met and warmup_met:
        if "INDICATOR_NONCOMPUTABLE" not in ordered_findings:
            ordered_findings.append("INDICATOR_NONCOMPUTABLE")

    blockers = list(QUALITY_BLOCKERS)
    if structural:
        status: Status = "INVALID_SERIES"
        blockers.append("SERIES_STRUCTURAL_INVALID")
        actual_eval = 0
        actual_forward = {h: 0 for h in FORWARD_HORIZONS}
    elif not min_met or not warmup_met or not indicators_ok:
        status = "INSUFFICIENT_DATA"
        blockers.append("INDICATOR_INPUT_INSUFFICIENT")
        actual_eval = 0
        actual_forward = {h: 0 for h in FORWARD_HORIZONS}
    elif lag is not None and lag > MAX_CALENDAR_LAG:
        status = "STALE_REFERENCE"
        blockers.append("REFERENCE_CALENDAR_LAG_EXCEEDED")
        actual_eval = 0
        actual_forward = {h: 0 for h in FORWARD_HORIZONS}
    else:
        status = "REFERENCE_DIAGNOSTIC_OK"
        # Structural OK still forbids live analysis / signals / alerts.
        blockers.append("BACKTEST_PERMISSION_NOT_GRANTED")
        # Theoretical observation bounds are reported, but actual usable
        # research samples remain blocked until a separate SIG03B policy.
        actual_eval = 0
        actual_forward = {h: 0 for h in FORWARD_HORIZONS}
        blockers.append("HISTORICAL_EVALUATION_ENGINE_PENDING")

    return ReferenceDataReadiness(
        status=status,
        total_stored_count=total_stored,
        valid_observation_count=valid_n,
        out_of_window_excluded_count=out_of_window,
        requested_window_start=requested_start,
        requested_window_end=requested_end,
        observation_span_start=valid_dates[0] if valid_dates else None,
        observation_span_end=valid_dates[-1] if valid_dates else None,
        latest_session_date=latest_session,
        latest_allowed_date=latest_allowed_date,
        calendar_lag_days=lag,
        indicator_warmup_met=warmup_met,
        min_observations_met=min_met,
        indicators_computable=indicators_ok,
        theoretical_evaluation_point_upper_bound=theoretical_eval,
        theoretical_forward_return_sample_upper_bounds=dict(theoretical_forward),
        actual_backtest_eligible_evaluation_points=actual_eval,
        actual_forward_return_sample_counts=dict(actual_forward),
        findings=tuple(ordered_findings),
        blockers=tuple(blockers),
    )
