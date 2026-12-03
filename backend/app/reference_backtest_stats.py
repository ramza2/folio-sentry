"""SIG03C: reference backtest research stats (offline, non-authorizing).

Recomputes SIG03B historical replay directly from the original RAW series —
never accepts forged or caller-supplied assessments — then measures forward
close-change rates at 1 / 5 / 10 / 20 **observation steps** ahead of each
scored cutoff. Evaluation inputs and future outcomes stay separate: returns
never feed back into scores.

Research-only nonfinal RAW close-change rates. Not real fills, PnL, or
strategy returns. No dividends, corporate-action adjustments, fees, or
slippage. Trading-day / session completeness is unverified. Overlapping
horizon samples are non-independent. This module never claims statistical
significance or strategy validation success.

No DB, network, KIS, API, UI, persistence, trade signals, or alerts.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from typing import Literal, Mapping, Sequence

from app.market_data import InstrumentIdentity
from app.price_quality import UnverifiedPriceBar, analysis_eligible
from app.reference_data_readiness import FORWARD_HORIZONS as SIG03A_FORWARD_HORIZONS
from app.reference_historical_replay import (
    MAX_INPUT_BARS,
    SCORED_STATUSES,
    HistoricalReplayResult,
    ReplayError,
    replay_reference_history,
)

POLICY_VERSION = "SIG03C_REFERENCE_BACKTEST_STATS_V1"
# Same hard bound as SIG03B (compute / memory guard).
assert MAX_INPUT_BARS == 120
FORWARD_HORIZONS = SIG03A_FORWARD_HORIZONS  # (1, 5, 10, 20) observation steps
assert FORWARD_HORIZONS == (1, 5, 10, 20)

# Caution threshold only — never a significance or validation gate.
MIN_SAMPLE_THRESHOLD = 20

# Inherited SIG03B markers that contradict a completed SIG03C OK result.
COMPLETED_CONTRADICTIONS = frozenset({
    "FORWARD_RETURNS_NOT_COMPUTED",
    "FORWARD_RETURNS_DEFERRED_TO_SIG03C",
})

BiasStatus = Literal["UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED"]
StatsGroup = Literal["UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED", "ALL_SCORED"]
OutcomeDirection = Literal["UP", "DOWN", "FLAT"]
BacktestStatus = Literal["REFERENCE_BACKTEST_STATS_OK", "INVALID_SERIES"]
SampleStatus = Literal["NO_SAMPLES", "LOW_SAMPLE", "THRESHOLD_MET"]

QUALITY_BLOCKERS = (
    "REFERENCE_ONLY",
    "FINALITY_UNVERIFIED",
    "SESSION_COVERAGE_UNVERIFIED",
    "CORPORATE_ACTIONS_UNVERIFIED",
    "SIGNAL_POLICY_NOT_APPROVED",
    "ANALYSIS_ELIGIBILITY_BLOCKED",
    "RETROSPECTIVE_REPLAY_ONLY",
    "CONTEMPORANEOUS_AVAILABILITY_UNVERIFIED",
    "TRADING_DAY_COMPLETENESS_UNVERIFIED",
    "OVERLAPPING_SAMPLES_NON_INDEPENDENT",
    "RAW_CLOSE_CHANGE_RESEARCH_ONLY",
    "NO_FILLS_PNL_OR_STRATEGY_RETURN",
    "NO_DIVIDENDS_FEES_SLIPPAGE",
    "STATISTICAL_SIGNIFICANCE_NOT_CLAIMED",
    "STRATEGY_VALIDATION_SUCCESS_NOT_CLAIMED",
)


class BacktestStatsError(ValueError):
    """Fixed error code only; never includes prices or private values."""


@dataclass(frozen=True)
class ForwardHorizonOutcome:
    """One scored cutoff's close-change at a fixed observation horizon."""

    horizon: int
    complete: bool
    # (future_close - entry_close) / entry_close when complete; else None.
    close_change_rate: Decimal | None
    direction: OutcomeDirection | None
    trading_day_completeness_verified: Literal[False] = False


@dataclass(frozen=True)
class ScoredCutoffForward:
    """Scored SIG03B cutoff paired with forward outcomes (scores unchanged)."""

    evaluation_date: date
    bias_status: BiasStatus
    up_score: int
    down_score: int
    horizons: tuple[ForwardHorizonOutcome, ...]
    reference_only: Literal[True] = True
    analysis_eligible: Literal[False] = False
    signal_eligible: Literal[False] = False
    trade_signal: None = None
    alert_allowed: Literal[False] = False


@dataclass(frozen=True)
class BiasHorizonStats:
    """Aggregate research stats for one bias group × one horizon."""

    group: StatsGroup
    horizon: int
    sample_count: int
    incomplete_count: int
    mean_return: Decimal | None
    median_return: Decimal | None
    up_count: int
    down_count: int
    flat_count: int
    # UP/DOWN only; flat in denominator; MIXED / ALL_SCORED / zero → null.
    directional_hit_rate: Decimal | None
    # Explicit status; ``low_sample`` remains True iff status == LOW_SAMPLE.
    sample_status: SampleStatus
    low_sample: bool
    trading_day_completeness_verified: Literal[False] = False


@dataclass(frozen=True)
class BacktestResearchResult:
    """Series-level research stats — never a live signal authorization."""

    status: BacktestStatus
    replay_status: str
    successful_scored_cutoff_count: int
    scored_cutoffs: tuple[ScoredCutoffForward, ...]
    stats: tuple[BiasHorizonStats, ...]
    findings: tuple[str, ...]
    blockers: tuple[str, ...]
    min_sample_threshold: int = MIN_SAMPLE_THRESHOLD
    policy_version: Literal["SIG03C_REFERENCE_BACKTEST_STATS_V1"] = POLICY_VERSION
    reference_only: Literal[True] = True
    analysis_eligible: Literal[False] = False
    signal_eligible: Literal[False] = False
    trade_signal: None = None
    alert_allowed: Literal[False] = False
    retrospective_replay_only: Literal[True] = True
    contemporaneous_availability_verified: Literal[False] = False
    trading_day_completeness_verified: Literal[False] = False
    statistical_significance_claimed: Literal[False] = False
    strategy_validation_success_claimed: Literal[False] = False
    fills_or_strategy_pnl: Literal[False] = False
    dividends_fees_slippage_included: Literal[False] = False
    overlapping_samples_independent: Literal[False] = False


def _unique(codes: Sequence[str]) -> tuple[str, ...]:
    ordered: list[str] = []
    for code in codes:
        if code not in ordered:
            ordered.append(code)
    return tuple(ordered)


def _sample_status(sample_count: int) -> SampleStatus:
    if sample_count <= 0:
        return "NO_SAMPLES"
    if sample_count < MIN_SAMPLE_THRESHOLD:
        return "LOW_SAMPLE"
    return "THRESHOLD_MET"


def _median(values: Sequence[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        if n % 2 == 1:
            return +ordered[mid]
        return +(ordered[mid - 1] + ordered[mid]) / Decimal(2)


def _mean(values: Sequence[Decimal]) -> Decimal | None:
    if not values:
        return None
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        total = sum(values, Decimal(0))
        return +(total / Decimal(n)) if (n := len(values)) else None


def _direction_of(rate: Decimal) -> OutcomeDirection:
    if rate > 0:
        return "UP"
    if rate < 0:
        return "DOWN"
    return "FLAT"


def _close_change_rate(entry: Decimal, future: Decimal) -> Decimal:
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        if entry <= 0:
            raise BacktestStatsError("SIG03C_ENTRY_CLOSE_INVALID")
        return +(future - entry) / entry


def _index_by_date(
    bars: Sequence[UnverifiedPriceBar],
) -> dict[date, int]:
    return {bar.session_date: idx for idx, bar in enumerate(bars)}


def _horizon_outcome(
    *,
    entry_close: Decimal,
    entry_index: int,
    horizon: int,
    series: Sequence[UnverifiedPriceBar],
) -> ForwardHorizonOutcome:
    future_index = entry_index + horizon
    if future_index >= len(series):
        return ForwardHorizonOutcome(
            horizon=horizon,
            complete=False,
            close_change_rate=None,
            direction=None,
        )
    rate = _close_change_rate(entry_close, series[future_index].close)
    return ForwardHorizonOutcome(
        horizon=horizon,
        complete=True,
        close_change_rate=rate,
        direction=_direction_of(rate),
    )


def _aggregate_group(
    *,
    group: StatsGroup,
    horizon: int,
    rates: list[Decimal],
    incomplete_count: int,
) -> BiasHorizonStats:
    sample_count = len(rates)
    up = sum(1 for r in rates if r > 0)
    down = sum(1 for r in rates if r < 0)
    flat = sum(1 for r in rates if r == 0)
    assert up + down + flat == sample_count

    hit_rate: Decimal | None = None
    if sample_count > 0 and group in ("UPWARD_BIAS", "DOWNWARD_BIAS"):
        hits = up if group == "UPWARD_BIAS" else down
        with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
            # Flat is not a hit but stays in the directional denominator.
            hit_rate = +Decimal(hits) / Decimal(sample_count)

    status = _sample_status(sample_count)
    return BiasHorizonStats(
        group=group,
        horizon=horizon,
        sample_count=sample_count,
        incomplete_count=incomplete_count,
        mean_return=_mean(rates),
        median_return=_median(rates),
        up_count=up,
        down_count=down,
        flat_count=flat,
        directional_hit_rate=hit_rate,
        sample_status=status,
        low_sample=(status == "LOW_SAMPLE"),
    )


def _build_stats(
    scored: Sequence[ScoredCutoffForward],
) -> tuple[BiasHorizonStats, ...]:
    out: list[BiasHorizonStats] = []
    groups: tuple[StatsGroup, ...] = (
        "UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED", "ALL_SCORED",
    )
    for horizon in FORWARD_HORIZONS:
        for group in groups:
            rates: list[Decimal] = []
            incomplete = 0
            for cutoff in scored:
                if group != "ALL_SCORED" and cutoff.bias_status != group:
                    continue
                outcome = next(h for h in cutoff.horizons if h.horizon == horizon)
                if not outcome.complete:
                    incomplete += 1
                    continue
                assert outcome.close_change_rate is not None
                rates.append(outcome.close_change_rate)
            out.append(
                _aggregate_group(
                    group=group,
                    horizon=horizon,
                    rates=rates,
                    incomplete_count=incomplete,
                )
            )
    return tuple(out)


def _scored_forwards(
    replay: HistoricalReplayResult,
    series: Sequence[UnverifiedPriceBar],
) -> tuple[ScoredCutoffForward, ...]:
    """Pair each scored replay point with forward close-change outcomes.

    Uses only the chronological RAW closes after the cutoff index. Never
    re-invokes SIG02A with future bars.
    """
    by_date = _index_by_date(series)
    scored: list[ScoredCutoffForward] = []
    for point in replay.points:
        if point.status not in SCORED_STATUSES:
            continue
        if point.up_score is None or point.down_score is None:
            raise BacktestStatsError("SIG03C_SCORED_POINT_MISSING_SCORES")
        idx = by_date.get(point.evaluation_date)
        if idx is None:
            raise BacktestStatsError("SIG03C_CUTOFF_NOT_IN_SERIES")
        entry_close = series[idx].close
        horizons = tuple(
            _horizon_outcome(
                entry_close=entry_close,
                entry_index=idx,
                horizon=horizon,
                series=series,
            )
            for horizon in FORWARD_HORIZONS
        )
        scored.append(
            ScoredCutoffForward(
                evaluation_date=point.evaluation_date,
                bias_status=point.status,  # type: ignore[arg-type]
                up_score=point.up_score,
                down_score=point.down_score,
                horizons=horizons,
            )
        )
    return tuple(scored)


def _chronological_series_from_replay_points(
    bars: Sequence[UnverifiedPriceBar],
    replay: HistoricalReplayResult,
) -> tuple[UnverifiedPriceBar, ...]:
    """Rebuild the same chronological RAW series SIG03B walked.

    Prefer evaluation dates from replay points when present; for
    INVALID_SERIES there are no points and callers should not reach here.
    """
    if replay.status != "REFERENCE_REPLAY_OK":
        raise BacktestStatsError("SIG03C_REPLAY_NOT_OK")
    wanted = {point.evaluation_date for point in replay.points}
    # Replay points cover every structurally valid observation ≤ cutoff.
    # Filter the caller series to those dates in chronological order.
    series = tuple(bar for bar in bars if bar.session_date in wanted)
    if len(series) != len(replay.points):
        raise BacktestStatsError("SIG03C_SERIES_POINT_MISMATCH")
    for bar, point in zip(series, replay.points):
        if bar.session_date != point.evaluation_date:
            raise BacktestStatsError("SIG03C_SERIES_POINT_ORDER_MISMATCH")
    return series


def _strip_completed_contradictions(
    codes: Sequence[str],
) -> tuple[str, ...]:
    return tuple(code for code in codes if code not in COMPLETED_CONTRADICTIONS)


def _contract_findings(
    *,
    input_count: int,
    scored_count: int,
    stats: Sequence[BiasHorizonStats],
    base: Sequence[str],
) -> tuple[str, ...]:
    findings = list(base)
    for code in (
        "RAW_CLOSE_CHANGE_RESEARCH_ONLY",
        "TRADING_DAY_COMPLETENESS_UNVERIFIED",
        "OVERLAPPING_SAMPLES_NON_INDEPENDENT",
        "NO_FILLS_PNL_OR_STRATEGY_RETURN",
        "NO_DIVIDENDS_FEES_SLIPPAGE",
        "STATISTICAL_SIGNIFICANCE_NOT_CLAIMED",
        "STRATEGY_VALIDATION_SUCCESS_NOT_CLAIMED",
        "FORWARD_OUTCOMES_SEPARATED_FROM_EVALUATION",
    ):
        if code not in findings:
            findings.append(code)
    if input_count == 0 and "EMPTY_INPUT" not in findings:
        findings.append("EMPTY_INPUT")
    if scored_count == 0 and "NO_SCORED_CUTOFFS" not in findings:
        findings.append("NO_SCORED_CUTOFFS")
    if any(s.incomplete_count > 0 for s in stats):
        if "INCOMPLETE_FORWARD_SAMPLES_PRESENT" not in findings:
            findings.append("INCOMPLETE_FORWARD_SAMPLES_PRESENT")
    if any(s.low_sample for s in stats) and "LOW_SAMPLE" not in findings:
        findings.append("LOW_SAMPLE")
    return tuple(findings)


def compute_reference_backtest_stats(
    bars: Sequence[UnverifiedPriceBar],
    *,
    identity: InstrumentIdentity,
    latest_allowed_date: date,
) -> BacktestResearchResult:
    """Compute research forward close-change stats from a fresh SIG03B replay.

    Always recomputes ``replay_reference_history`` from ``bars``. Callers
    cannot inject assessments. Structural failures fail closed with empty
    stats. Incomplete forward samples are counted separately and excluded
    from mean / median / hit-rate aggregates.
    """
    if not isinstance(identity, InstrumentIdentity):
        raise BacktestStatsError("SIG03C_IDENTITY_INVALID")
    if type(latest_allowed_date) is not date:
        raise BacktestStatsError("SIG03C_LATEST_ALLOWED_INVALID")
    rows = tuple(bars)
    if len(rows) > MAX_INPUT_BARS:
        raise BacktestStatsError("SIG03C_INPUT_TOO_LARGE")
    if analysis_eligible(
        quality_status="PARTIAL", is_final=False, source_observed_at=None,
    ):
        raise BacktestStatsError("SIG03C_ANALYSIS_GATE_BROKEN")

    try:
        replay = replay_reference_history(
            rows,
            identity=identity,
            latest_allowed_date=latest_allowed_date,
        )
    except ReplayError as exc:
        # Preserve SIG03B bound / identity codes under SIG03C namespace when
        # the same guard already fired above; otherwise re-raise.
        raise BacktestStatsError(str(exc)) from exc

    blockers = _unique(tuple(QUALITY_BLOCKERS) + replay.blockers)

    if replay.status == "INVALID_SERIES":
        # Keep inherited SIG03B forward-defer markers on structural failure.
        empty_stats = _build_stats(())
        findings = _contract_findings(
            input_count=len(rows),
            scored_count=0,
            stats=empty_stats,
            base=replay.findings,
        )
        return BacktestResearchResult(
            status="INVALID_SERIES",
            replay_status=replay.status,
            successful_scored_cutoff_count=0,
            scored_cutoffs=(),
            stats=empty_stats,
            findings=findings,
            blockers=blockers,
        )

    series = _chronological_series_from_replay_points(rows, replay)
    scored = _scored_forwards(replay, series)
    if len(scored) != replay.successful_replay_count:
        raise BacktestStatsError("SIG03C_SCORED_COUNT_MISMATCH")

    stats = _build_stats(scored)
    # Completed SIG03C OK results must not keep contradictory "not computed /
    # deferred to SIG03C" inheritance from the SIG03B replay envelope.
    findings = _strip_completed_contradictions(
        _contract_findings(
            input_count=len(rows),
            scored_count=len(scored),
            stats=stats,
            base=replay.findings,
        )
    )
    blockers = _strip_completed_contradictions(blockers)

    return BacktestResearchResult(
        status="REFERENCE_BACKTEST_STATS_OK",
        replay_status=replay.status,
        successful_scored_cutoff_count=len(scored),
        scored_cutoffs=scored,
        stats=stats,
        findings=findings,
        blockers=blockers,
    )


def stats_by_group_horizon(
    result: BacktestResearchResult,
) -> Mapping[tuple[StatsGroup, int], BiasHorizonStats]:
    """Convenience index for tests/docs; pure view over ``result.stats``."""
    return {(s.group, s.horizon): s for s in result.stats}
