"""SIG03B: offline historical reference replay (research only).

Each past observation date is an evaluation cutoff. Inputs are RAW daily bars
inside the trailing max-90-calendar-day window up to that cutoff. Reuses
SIG03A structural diagnosis and the SIG02A assessment engine — no separate
scoring algorithm.

This is a retrospective replay of currently stored past prices. It is NOT
proof that those bars were available, final, or free of later corrections at
the historical evaluation time. Forward returns / performance stats belong
to SIG03C and are intentionally omitted here.

No DB, network, KIS, API, UI, persistence, trade signals, or alerts.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal, Sequence

from decimal import Decimal

from app.market_data import InstrumentIdentity
from app.price_quality import (
    DECIMAL_LIMIT,
    VOLUME_LIMIT,
    UnverifiedPriceBar,
    analysis_eligible,
)
from app.reference_data_readiness import (
    MAX_CALENDAR_DAYS,
    diagnose_reference_data_readiness,
)
from app.reference_indicators import MAX_ROWS as SIG01_MAX_ROWS
from app.reference_strategy import (
    POLICY_VERSION as SIG02A_POLICY_VERSION,
    Reason,
    assess_reference_trend,
)

POLICY_VERSION = "SIG03B_REFERENCE_REPLAY_V1"
# Hard bound on caller-supplied series length (compute / memory guard).
# Per-cutoff windows remain ≤ SIG01 MAX_ROWS via the 90-calendar-day slice.
MAX_INPUT_BARS = 120

SCORED_STATUSES = frozenset({"UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED"})

ReplayStatus = Literal["REFERENCE_REPLAY_OK", "INVALID_SERIES"]
PointStatus = Literal[
    "UPWARD_BIAS",
    "DOWNWARD_BIAS",
    "MIXED",
    "INSUFFICIENT_DATA",
    "STALE_REFERENCE",
]

QUALITY_BLOCKERS = (
    "REFERENCE_ONLY",
    "FINALITY_UNVERIFIED",
    "SESSION_COVERAGE_UNVERIFIED",
    "CORPORATE_ACTIONS_UNVERIFIED",
    "SIGNAL_POLICY_NOT_APPROVED",
    "ANALYSIS_ELIGIBILITY_BLOCKED",
    "RETROSPECTIVE_REPLAY_ONLY",
    "CONTEMPORANEOUS_AVAILABILITY_UNVERIFIED",
    "FORWARD_RETURNS_NOT_COMPUTED",
)


class ReplayError(ValueError):
    """Fixed error code only; never includes prices or private values."""


@dataclass(frozen=True)
class HistoricalReplayPoint:
    """One cutoff's SIG02A assessment over the trailing RAW window."""

    evaluation_date: date
    status: PointStatus
    input_count: int
    up_score: int | None
    down_score: int | None
    reasons: tuple[Reason, ...]
    cautions: tuple[str, ...]
    blockers: tuple[str, ...]
    policy_version: Literal["SIG03B_REFERENCE_REPLAY_V1"] = POLICY_VERSION
    assessment_policy_version: Literal["SIG02A_REFERENCE_V1"] = SIG02A_POLICY_VERSION
    reference_only: Literal[True] = True
    analysis_eligible: Literal[False] = False
    signal_eligible: Literal[False] = False
    trade_signal: None = None
    alert_allowed: Literal[False] = False
    contemporaneous_availability_verified: Literal[False] = False


@dataclass(frozen=True)
class HistoricalReplayResult:
    """Series-level retrospective replay — never a live signal authorization."""

    status: ReplayStatus
    points: tuple[HistoricalReplayPoint, ...]
    # SIG03A observation-count formula at the series cutoff (not permission).
    theoretical_evaluation_point_upper_bound: int
    # Points that produced scores (MIXED / UPWARD_BIAS / DOWNWARD_BIAS).
    successful_replay_count: int
    readiness_status: str
    total_stored_count: int
    findings: tuple[str, ...]
    blockers: tuple[str, ...]
    policy_version: Literal["SIG03B_REFERENCE_REPLAY_V1"] = POLICY_VERSION
    reference_only: Literal[True] = True
    analysis_eligible: Literal[False] = False
    signal_eligible: Literal[False] = False
    trade_signal: None = None
    alert_allowed: Literal[False] = False
    retrospective_replay_only: Literal[True] = True
    contemporaneous_availability_verified: Literal[False] = False
    forward_returns_computed: Literal[False] = False


def _window_start(cutoff: date) -> date:
    return cutoff - timedelta(days=MAX_CALENDAR_DAYS - 1)


def _ohlcv_ok(bar: UnverifiedPriceBar) -> bool:
    """Same structural OHLCV bounds as SIG03A (duplicated to avoid private import)."""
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


def _collect_chronological_valid(
    bars: Sequence[UnverifiedPriceBar],
    *,
    latest_allowed_date: date,
) -> tuple[UnverifiedPriceBar, ...] | None:
    """Return chronological RAW bars ≤ cutoff, or None on structural failure.

    Mirrors SIG03A structural rules (fail closed on any defect). Out-of-window
    bars relative to the series cutoff are retained so earlier evaluation
    dates can still form their own trailing windows.
    """
    valid: list[UnverifiedPriceBar] = []
    seen: set[date] = set()
    previous: date | None = None
    for bar in bars:
        if not _reference_contract_ok(bar):
            return None
        day = bar.session_date
        if type(day) is not date:
            return None
        if day > latest_allowed_date:
            return None
        if day.weekday() >= 5:
            return None
        if not _ohlcv_ok(bar):
            return None
        if bar.price_basis != "RAW":
            return None
        if day in seen:
            return None
        if previous is not None and day < previous:
            return None
        seen.add(day)
        previous = day
        valid.append(bar)
    return tuple(valid)


def _point_blockers(assessment_blockers: tuple[str, ...]) -> tuple[str, ...]:
    ordered: list[str] = []
    for code in assessment_blockers + QUALITY_BLOCKERS:
        if code not in ordered:
            ordered.append(code)
    return tuple(ordered)


def replay_reference_history(
    bars: Sequence[UnverifiedPriceBar],
    *,
    identity: InstrumentIdentity,
    latest_allowed_date: date,
) -> HistoricalReplayResult:
    """Replay SIG02A at every past observation cutoff (max-90d RAW window).

    Distinguishes SIG03A ``theoretical_evaluation_point_upper_bound`` (single
    series-cutoff observation formula) from ``successful_replay_count`` (actual
    scored cutoffs across the retrospective walk). Does not change SIG03A
    safety contracts: readiness actual backtest samples stay caller-owned /
    zero there; this module never grants analysis, signals, or alerts.
    """
    if not isinstance(identity, InstrumentIdentity):
        raise ReplayError("SIG03B_IDENTITY_INVALID")
    if type(latest_allowed_date) is not date:
        raise ReplayError("SIG03B_LATEST_ALLOWED_INVALID")
    rows = tuple(bars)
    if len(rows) > MAX_INPUT_BARS:
        raise ReplayError("SIG03B_INPUT_TOO_LARGE")
    # Preserve the MD-03 hard stop in this path as well.
    if analysis_eligible(
        quality_status="PARTIAL", is_final=False, source_observed_at=None,
    ):
        raise ReplayError("SIG03B_ANALYSIS_GATE_BROKEN")

    readiness = diagnose_reference_data_readiness(
        rows,
        identity=identity,
        latest_allowed_date=latest_allowed_date,
    )
    theoretical = readiness.theoretical_evaluation_point_upper_bound
    findings = list(readiness.findings)
    if "RETROSPECTIVE_REPLAY_NOT_CONTEMPORANEOUS" not in findings:
        findings.append("RETROSPECTIVE_REPLAY_NOT_CONTEMPORANEOUS")
    if "FORWARD_RETURNS_DEFERRED_TO_SIG03C" not in findings:
        findings.append("FORWARD_RETURNS_DEFERRED_TO_SIG03C")

    series_blockers = list(QUALITY_BLOCKERS)
    for code in readiness.blockers:
        if code not in series_blockers:
            series_blockers.append(code)

    if readiness.status == "INVALID_SERIES":
        return HistoricalReplayResult(
            status="INVALID_SERIES",
            points=(),
            theoretical_evaluation_point_upper_bound=theoretical,
            successful_replay_count=0,
            readiness_status=readiness.status,
            total_stored_count=readiness.total_stored_count,
            findings=tuple(findings),
            blockers=tuple(series_blockers),
        )

    valid = _collect_chronological_valid(
        rows, latest_allowed_date=latest_allowed_date,
    )
    # Structural OK according to SIG03A must also pass the strict collector;
    # disagreement fail-closes rather than inventing scores.
    if valid is None:
        series_blockers.append("SERIES_STRUCTURAL_INVALID")
        return HistoricalReplayResult(
            status="INVALID_SERIES",
            points=(),
            theoretical_evaluation_point_upper_bound=theoretical,
            successful_replay_count=0,
            readiness_status="INVALID_SERIES",
            total_stored_count=len(rows),
            findings=tuple(findings) + ("REPLAY_COLLECTOR_STRUCTURAL_REJECT",),
            blockers=tuple(series_blockers),
        )

    points: list[HistoricalReplayPoint] = []
    left = 0
    for right, bar in enumerate(valid):
        cutoff = bar.session_date
        start = _window_start(cutoff)
        while left <= right and valid[left].session_date < start:
            left += 1
        window = valid[left : right + 1]
        if len(window) > SIG01_MAX_ROWS:
            raise ReplayError("SIG03B_WINDOW_TOO_LARGE")
        assessment = assess_reference_trend(
            window, latest_allowed_date=cutoff,
        )
        # Hide scores on insufficient / stale — trust SIG02A nulling.
        if assessment.status in ("INSUFFICIENT_DATA", "STALE_REFERENCE"):
            assert assessment.up_score is None and assessment.down_score is None
        points.append(
            HistoricalReplayPoint(
                evaluation_date=cutoff,
                status=assessment.status,  # type: ignore[arg-type]
                input_count=assessment.input_rows,
                up_score=assessment.up_score,
                down_score=assessment.down_score,
                reasons=assessment.reasons,
                cautions=assessment.cautions,
                blockers=_point_blockers(assessment.blockers),
            )
        )

    successful = sum(1 for point in points if point.status in SCORED_STATUSES)
    return HistoricalReplayResult(
        status="REFERENCE_REPLAY_OK",
        points=tuple(points),
        theoretical_evaluation_point_upper_bound=theoretical,
        successful_replay_count=successful,
        readiness_status=readiness.status,
        total_stored_count=readiness.total_stored_count,
        findings=tuple(findings),
        blockers=tuple(series_blockers),
    )
