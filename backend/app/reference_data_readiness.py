"""SIG03A: offline reference data-quality / analysis-readiness diagnosis.

Counts stored bars versus structurally valid observations inside a bounded
analysis window. Reports indicator warm-up, lag, weekday-gap cautions and
research-only forward-return sample sizes. Never promotes finality, never
authorizes trade signals or alerts, and never touches DB/network/KIS.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, Mapping, Sequence

from app.market_data import InstrumentIdentity, KIS_MARKET
from app.price_quality import (
    DECIMAL_LIMIT,
    VOLUME_LIMIT,
    UnverifiedPriceBar,
    analysis_eligible,
)

POLICY_VERSION = "SIG03A_REFERENCE_V1"
MIN_OBSERVATIONS = 60
INDICATOR_WARMUP_ROWS = 60  # SMA60 / SIG02 required warm-up on observation rows
MAX_CALENDAR_DAYS = 90
MAX_CALENDAR_LAG = 5  # coarse stale heuristic; not exchange-calendar evidence
FORWARD_HORIZONS = (1, 5, 10, 20)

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
)


class ReadinessError(ValueError):
    """Fixed error code only; never includes prices or private values."""


@dataclass(frozen=True)
class ReferenceDataReadiness:
    """Structural diagnosis only — never a trading or alert authorization."""

    status: Status
    total_stored_count: int
    valid_observation_count: int
    analysis_window_start: date | None
    analysis_window_end: date | None
    latest_session_date: date | None
    latest_allowed_date: date
    calendar_lag_days: int | None
    indicator_warmup_met: bool
    min_observations_met: bool
    backtest_eligible_evaluation_points: int
    forward_return_sample_counts: Mapping[int, int]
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


def _identity_basis_ok(
    identity: InstrumentIdentity,
    bar: UnverifiedPriceBar,
    *,
    expected_price_basis: Literal["RAW", "ADJUSTED"],
) -> bool:
    meta = KIS_MARKET.get(identity.exchange_mic)
    if meta is None or (identity.market, identity.currency) != meta[:2]:
        return False
    return bar.price_basis == expected_price_basis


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


def _forward_counts(valid_n: int) -> dict[int, int]:
    # Research-only sample sizes after indicator warm-up. Not permission.
    eligible = max(0, valid_n - INDICATOR_WARMUP_ROWS + 1)
    return {horizon: max(0, eligible - horizon) for horizon in FORWARD_HORIZONS}


def diagnose_reference_data_readiness(
    bars: Sequence[UnverifiedPriceBar],
    *,
    identity: InstrumentIdentity,
    latest_allowed_date: date,
    expected_price_basis: Literal["RAW", "ADJUSTED"] = "RAW",
) -> ReferenceDataReadiness:
    """Diagnose stored vs valid observations for reference-only research.

    Distinguishes total stored count from structurally valid observations in
    the analysis window. Weekday gaps only mark calendar completeness as
    unverified; holidays are never asserted. Forward-return counts are
    diagnostic sample sizes only — analysis_eligible and alert_allowed stay
    false regardless of counts.
    """
    if not isinstance(identity, InstrumentIdentity):
        raise ReadinessError("SIG03_IDENTITY_INVALID")
    if type(latest_allowed_date) is not date:
        raise ReadinessError("SIG03_LATEST_ALLOWED_INVALID")
    if expected_price_basis not in ("RAW", "ADJUSTED"):
        raise ReadinessError("SIG03_PRICE_BASIS_INVALID")
    # Keep the hard MD-03 gate in the diagnostic path so a future policy
    # change cannot silently authorize analysis from this module alone.
    if analysis_eligible(
        quality_status="PARTIAL", is_final=False, source_observed_at=None,
    ):
        raise ReadinessError("SIG03_ANALYSIS_GATE_BROKEN")

    rows = tuple(bars)
    total_stored = len(rows)
    window_start = _window_start(latest_allowed_date)
    findings: list[str] = []
    valid: list[UnverifiedPriceBar] = []
    seen_dates: set[date] = set()
    previous_date: date | None = None
    order_broken = False

    for bar in rows:
        if not _reference_contract_ok(bar):
            findings.append("REFERENCE_CONTRACT_VIOLATION")
            continue
        day = bar.session_date
        if type(day) is not date:
            findings.append("SESSION_DATE_INVALID")
            continue
        if day > latest_allowed_date:
            findings.append("FUTURE_TRADING_DAY")
            continue
        if day.weekday() >= 5:
            findings.append("WEEKEND_SESSION")
            continue
        if not _ohlcv_ok(bar):
            findings.append("ABNORMAL_OHLCV")
            continue
        if not _identity_basis_ok(
            identity, bar, expected_price_basis=expected_price_basis,
        ):
            findings.append("CURRENCY_MARKET_BASIS_MISMATCH")
            continue
        if day in seen_dates or (previous_date is not None and day <= previous_date):
            findings.append("DUPLICATE_OR_REVERSE_ORDER")
            order_broken = True
            continue
        if day < window_start:
            # Outside the bounded analysis window: counted in total_stored only.
            previous_date = day
            seen_dates.add(day)
            continue
        seen_dates.add(day)
        previous_date = day
        valid.append(bar)

    # Stable unique finding codes in encounter order.
    ordered_findings: list[str] = []
    for code in findings:
        if code not in ordered_findings:
            ordered_findings.append(code)

    valid_dates = tuple(bar.session_date for bar in valid)
    ordered_findings.extend(
        code for code in _weekday_gap_codes(valid_dates)
        if code not in ordered_findings
    )
    # Completeness is never proven: even a gap-free weekday chain can hide
    # holidays, early closes or missing sessions.
    if "CALENDAR_COMPLETENESS_UNVERIFIED" not in ordered_findings:
        ordered_findings.append("CALENDAR_COMPLETENESS_UNVERIFIED")
    if "CORPORATE_ACTIONS_UNVERIFIED" not in ordered_findings:
        ordered_findings.append("CORPORATE_ACTIONS_UNVERIFIED")
    if "RAW_PARTIAL_NONFINAL_ONLY" not in ordered_findings:
        ordered_findings.append("RAW_PARTIAL_NONFINAL_ONLY")

    valid_n = len(valid)
    latest_session = valid[-1].session_date if valid else None
    lag = (
        (latest_allowed_date - latest_session).days
        if latest_session is not None else None
    )
    min_met = valid_n >= MIN_OBSERVATIONS
    warmup_met = valid_n >= INDICATOR_WARMUP_ROWS
    forward = _forward_counts(valid_n)
    eval_points = max(0, valid_n - INDICATOR_WARMUP_ROWS + 1)

    blockers = list(QUALITY_BLOCKERS)
    if order_broken and valid_n == 0 and total_stored > 0:
        status: Status = "INVALID_SERIES"
        blockers.append("SERIES_ORDER_INVALID")
    elif not min_met or not warmup_met:
        status = "INSUFFICIENT_DATA"
        blockers.append("INDICATOR_INPUT_INSUFFICIENT")
    elif lag is not None and lag > MAX_CALENDAR_LAG:
        status = "STALE_REFERENCE"
        blockers.append("REFERENCE_CALENDAR_LAG_EXCEEDED")
    else:
        status = "REFERENCE_DIAGNOSTIC_OK"
        # Structural OK still forbids live analysis / signals / alerts.
        blockers.append("BACKTEST_PERMISSION_NOT_GRANTED")

    return ReferenceDataReadiness(
        status=status,
        total_stored_count=total_stored,
        valid_observation_count=valid_n,
        analysis_window_start=valid_dates[0] if valid_dates else None,
        analysis_window_end=valid_dates[-1] if valid_dates else None,
        latest_session_date=latest_session,
        latest_allowed_date=latest_allowed_date,
        calendar_lag_days=lag,
        indicator_warmup_met=warmup_met,
        min_observations_met=min_met,
        backtest_eligible_evaluation_points=eval_points,
        forward_return_sample_counts=dict(forward),
        findings=tuple(ordered_findings),
        blockers=tuple(blockers),
    )
