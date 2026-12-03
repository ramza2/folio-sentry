"""Fixed-clock synthetic SIG03C tests. No KIS, DB, clock, alerts, or fills."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

import pytest

from app.market_data import InstrumentIdentity
from app.price_quality import UnverifiedPriceBar
from app.reference_backtest_stats import (
    COMPLETED_CONTRADICTIONS,
    FORWARD_HORIZONS,
    MAX_INPUT_BARS,
    MIN_SAMPLE_THRESHOLD,
    POLICY_VERSION,
    QUALITY_BLOCKERS,
    BacktestStatsError,
    ForwardHorizonOutcome,
    ScoredCutoffForward,
    _aggregate_group,
    _build_stats,
    compute_reference_backtest_stats,
    stats_by_group_horizon,
)
from app.reference_historical_replay import replay_reference_history
from app.reference_strategy import assess_reference_trend

FIXED_FETCH = datetime(2026, 12, 1, 22, 0, 2, tzinfo=timezone.utc)
SAMSUNG = InstrumentIdentity("KR", "XKRX", "005930", "KRW")
APPLE = InstrumentIdentity("US", "XNAS", "AAPL", "USD")
LATEST_SESSION = date(2026, 11, 30)
LATEST_ALLOWED = date(2026, 11, 30)


def _ending_weekdays(end: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return list(reversed(days))


def _bar(
    day: date,
    close: str = "100",
    *,
    volume: int = 100,
    basis: str = "RAW",
) -> UnverifiedPriceBar:
    value = Decimal(close)
    return UnverifiedPriceBar(
        session_date=day,
        price_basis=basis,  # type: ignore[arg-type]
        open=value,
        high=value + Decimal("1"),
        low=value - Decimal("1"),
        close=value,
        volume=volume,
        fetched_at=FIXED_FETCH,
    )


def _series(
    count: int,
    *,
    end: date = LATEST_SESSION,
    close: str = "100",
    volume: int = 100,
    closes: list[str] | None = None,
) -> list[UnverifiedPriceBar]:
    days = _ending_weekdays(end, count)
    if closes is not None:
        assert len(closes) == count
        return [_bar(day, close=closes[i], volume=volume) for i, day in enumerate(days)]
    return [_bar(day, close=close, volume=volume) for day in days]


def _trend_series(
    count: int,
    *,
    base: int,
    step: int,
    volume_boost_from: int | None = None,
) -> list[UnverifiedPriceBar]:
    closes = [str(base + step * i) for i in range(count)]
    rows = _series(count, closes=closes)
    start = count - 5 if volume_boost_from is None else volume_boost_from
    for i in range(start, count):
        rows[i] = replace(rows[i], volume=500)
    return rows


def _assert_completed_has_no_contradictions(result) -> None:
    if result.status != "REFERENCE_BACKTEST_STATS_OK":
        return
    assert COMPLETED_CONTRADICTIONS.isdisjoint(result.findings)
    assert COMPLETED_CONTRADICTIONS.isdisjoint(result.blockers)


def _stats(rows, identity=APPLE, **kwargs):
    result = compute_reference_backtest_stats(
        rows,
        identity=identity,
        latest_allowed_date=kwargs.get("latest_allowed_date", LATEST_ALLOWED),
    )
    assert result.reference_only is True
    assert result.analysis_eligible is False
    assert result.signal_eligible is False
    assert result.trade_signal is None
    assert result.alert_allowed is False
    assert result.retrospective_replay_only is True
    assert result.contemporaneous_availability_verified is False
    assert result.trading_day_completeness_verified is False
    assert result.statistical_significance_claimed is False
    assert result.strategy_validation_success_claimed is False
    assert result.fills_or_strategy_pnl is False
    assert result.dividends_fees_slippage_included is False
    assert result.overlapping_samples_independent is False
    assert result.policy_version == POLICY_VERSION
    assert result.min_sample_threshold == MIN_SAMPLE_THRESHOLD
    assert set(QUALITY_BLOCKERS) <= set(result.blockers) | COMPLETED_CONTRADICTIONS
    # Completed OK strips contradictions; invalid may still carry SIG03B deferrals.
    if result.status == "REFERENCE_BACKTEST_STATS_OK":
        _assert_completed_has_no_contradictions(result)
        assert set(QUALITY_BLOCKERS) <= set(result.blockers)
    assert "RAW_CLOSE_CHANGE_RESEARCH_ONLY" in result.findings
    assert "TRADING_DAY_COMPLETENESS_UNVERIFIED" in result.findings
    assert "STATISTICAL_SIGNIFICANCE_NOT_CLAIMED" in result.findings
    assert "STRATEGY_VALIDATION_SUCCESS_NOT_CLAIMED" in result.findings
    assert "FORWARD_OUTCOMES_SEPARATED_FROM_EVALUATION" in result.findings
    for cutoff in result.scored_cutoffs:
        assert cutoff.reference_only is True
        assert cutoff.analysis_eligible is False
        assert cutoff.signal_eligible is False
        assert cutoff.trade_signal is None
        assert cutoff.alert_allowed is False
        assert tuple(h.horizon for h in cutoff.horizons) == FORWARD_HORIZONS
        for outcome in cutoff.horizons:
            assert outcome.trading_day_completeness_verified is False
            if outcome.complete:
                assert isinstance(outcome.close_change_rate, Decimal)
                assert outcome.direction in ("UP", "DOWN", "FLAT")
            else:
                assert outcome.close_change_rate is None
                assert outcome.direction is None
    for stat in result.stats:
        assert stat.sample_status in ("NO_SAMPLES", "LOW_SAMPLE", "THRESHOLD_MET")
        assert stat.low_sample is (stat.sample_status == "LOW_SAMPLE")
        if stat.sample_status == "NO_SAMPLES":
            assert stat.sample_count == 0
            assert stat.mean_return is None
            assert stat.median_return is None
            assert stat.directional_hit_rate is None
        elif stat.sample_status == "LOW_SAMPLE":
            assert 0 < stat.sample_count < MIN_SAMPLE_THRESHOLD
        else:
            assert stat.sample_count >= MIN_SAMPLE_THRESHOLD
    return result


def _crafted_cutoff(
    day: date,
    bias: str,
    *,
    rates: dict[int, Decimal | None],
) -> ScoredCutoffForward:
    horizons = []
    for horizon in FORWARD_HORIZONS:
        rate = rates.get(horizon)
        if rate is None:
            horizons.append(
                ForwardHorizonOutcome(horizon, False, None, None),
            )
        else:
            direction = "UP" if rate > 0 else "DOWN" if rate < 0 else "FLAT"
            horizons.append(
                ForwardHorizonOutcome(horizon, True, rate, direction),  # type: ignore[arg-type]
            )
    return ScoredCutoffForward(
        evaluation_date=day,
        bias_status=bias,  # type: ignore[arg-type]
        up_score=4 if bias == "UPWARD_BIAS" else 0,
        down_score=4 if bias == "DOWNWARD_BIAS" else 0,
        horizons=tuple(horizons),
    )


def test_flat_series_up_down_flat_counts_and_mixed_hit_null():
    rows = _series(82)
    result = _stats(rows)
    assert result.status == "REFERENCE_BACKTEST_STATS_OK"
    assert result.replay_status == "REFERENCE_REPLAY_OK"
    assert result.successful_scored_cutoff_count >= 1
    assert all(c.bias_status == "MIXED" for c in result.scored_cutoffs)

    by = stats_by_group_horizon(result)
    for horizon in FORWARD_HORIZONS:
        mixed = by[("MIXED", horizon)]
        all_scored = by[("ALL_SCORED", horizon)]
        up_g = by[("UPWARD_BIAS", horizon)]
        down_g = by[("DOWNWARD_BIAS", horizon)]
        assert up_g.sample_count == 0 and up_g.sample_status == "NO_SAMPLES"
        assert down_g.sample_count == 0 and down_g.directional_hit_rate is None
        assert mixed.directional_hit_rate is None
        assert all_scored.directional_hit_rate is None
        if mixed.sample_count:
            assert mixed.flat_count == mixed.sample_count
            assert mixed.up_count == 0 and mixed.down_count == 0
            assert mixed.mean_return == Decimal(0)
            assert mixed.median_return == Decimal(0)
            assert all_scored.sample_count == mixed.sample_count


def test_directional_hit_rate_fixed_flat_in_denominator():
    """UP/DOWN hit rates with flat in the denominator — fixed expected values."""
    day0 = date(2026, 11, 3)
    days = [day0 + timedelta(days=i) for i in range(4)]
    # Two up (+0.10), one flat (0), one down (-0.05) → hit rate 2/4 for UPWARD.
    up_rates = {
        1: Decimal("0.10"),
        5: Decimal("0.10"),
        10: Decimal("0"),
        20: Decimal("-0.05"),
    }
    # Mirror for DOWNWARD: two down hits, one flat, one up miss → 2/4.
    down_rates = {
        1: Decimal("-0.10"),
        5: Decimal("-0.10"),
        10: Decimal("0"),
        20: Decimal("0.05"),
    }
    # One cutoff per rate set at horizon 1 only would under-specify other
    # horizons; instead build four UPWARD cutoffs with horizon-1 rates only.
    upward = [
        _crafted_cutoff(days[0], "UPWARD_BIAS", rates={1: Decimal("0.10"), 5: None, 10: None, 20: None}),
        _crafted_cutoff(days[1], "UPWARD_BIAS", rates={1: Decimal("0.10"), 5: None, 10: None, 20: None}),
        _crafted_cutoff(days[2], "UPWARD_BIAS", rates={1: Decimal("0"), 5: None, 10: None, 20: None}),
        _crafted_cutoff(days[3], "UPWARD_BIAS", rates={1: Decimal("-0.05"), 5: None, 10: None, 20: None}),
    ]
    downward = [
        _crafted_cutoff(days[0], "DOWNWARD_BIAS", rates={1: Decimal("-0.10"), 5: None, 10: None, 20: None}),
        _crafted_cutoff(days[1], "DOWNWARD_BIAS", rates={1: Decimal("-0.10"), 5: None, 10: None, 20: None}),
        _crafted_cutoff(days[2], "DOWNWARD_BIAS", rates={1: Decimal("0"), 5: None, 10: None, 20: None}),
        _crafted_cutoff(days[3], "DOWNWARD_BIAS", rates={1: Decimal("0.05"), 5: None, 10: None, 20: None}),
    ]
    mixed = [
        _crafted_cutoff(days[0], "MIXED", rates={1: Decimal("0.10"), 5: None, 10: None, 20: None}),
        _crafted_cutoff(days[1], "MIXED", rates={1: Decimal("-0.10"), 5: None, 10: None, 20: None}),
    ]

    up_stats = {s.group: s for s in _build_stats(upward) if s.horizon == 1}
    assert up_stats["UPWARD_BIAS"].sample_count == 4
    assert up_stats["UPWARD_BIAS"].up_count == 2
    assert up_stats["UPWARD_BIAS"].flat_count == 1
    assert up_stats["UPWARD_BIAS"].down_count == 1
    assert up_stats["UPWARD_BIAS"].directional_hit_rate == Decimal("0.5")
    assert up_stats["MIXED"].directional_hit_rate is None
    assert up_stats["ALL_SCORED"].directional_hit_rate is None
    assert up_stats["ALL_SCORED"].sample_count == 4

    down_stats = {s.group: s for s in _build_stats(downward) if s.horizon == 1}
    assert down_stats["DOWNWARD_BIAS"].sample_count == 4
    assert down_stats["DOWNWARD_BIAS"].down_count == 2
    assert down_stats["DOWNWARD_BIAS"].flat_count == 1
    assert down_stats["DOWNWARD_BIAS"].up_count == 1
    assert down_stats["DOWNWARD_BIAS"].directional_hit_rate == Decimal("0.5")
    assert down_stats["MIXED"].directional_hit_rate is None
    assert down_stats["ALL_SCORED"].directional_hit_rate is None

    mixed_stats = {s.group: s for s in _build_stats(mixed) if s.horizon == 1}
    assert mixed_stats["MIXED"].sample_count == 2
    assert mixed_stats["MIXED"].directional_hit_rate is None
    assert mixed_stats["ALL_SCORED"].directional_hit_rate is None
    # Silence unused lint for the rate maps used as documentation of intent.
    assert up_rates[1] == Decimal("0.10")
    assert down_rates[1] == Decimal("-0.10")


def test_upward_downward_hit_rate_end_to_end_fixed():
    """Monotone trend fixtures: exact hit rate 1.0; MIXED/ALL_SCORED null."""
    up_rows = _trend_series(90, base=200, step=2)
    up = _stats(up_rows)
    by_up = stats_by_group_horizon(up)
    up_h1 = by_up[("UPWARD_BIAS", 1)]
    assert up_h1.sample_count == 4
    assert up_h1.up_count == 4
    assert up_h1.down_count == 0
    assert up_h1.flat_count == 0
    assert up_h1.directional_hit_rate == Decimal("1")
    assert by_up[("MIXED", 1)].directional_hit_rate is None
    assert by_up[("ALL_SCORED", 1)].directional_hit_rate is None

    down_rows = _trend_series(90, base=800, step=-2)
    down = _stats(down_rows)
    by_down = stats_by_group_horizon(down)
    down_h1 = by_down[("DOWNWARD_BIAS", 1)]
    assert down_h1.sample_count == 4
    assert down_h1.down_count == 4
    assert down_h1.up_count == 0
    assert down_h1.flat_count == 0
    assert down_h1.directional_hit_rate == Decimal("1")
    assert by_down[("MIXED", 1)].directional_hit_rate is None
    assert by_down[("ALL_SCORED", 1)].directional_hit_rate is None


def test_sample_status_boundaries_0_1_19_20():
    cases = (
        (0, "NO_SAMPLES", False),
        (1, "LOW_SAMPLE", True),
        (19, "LOW_SAMPLE", True),
        (20, "THRESHOLD_MET", False),
    )
    for count, status, low in cases:
        rates = [Decimal("0.01")] * count
        # One flat when count >= 3 so flat stays in the directional denominator.
        if count >= 3:
            rates[1] = Decimal("0")
        agg = _aggregate_group(
            group="UPWARD_BIAS",
            horizon=1,
            rates=rates,
            incomplete_count=0,
        )
        assert agg.sample_count == count
        assert agg.sample_status == status
        assert agg.low_sample is low
        if count == 0:
            assert agg.directional_hit_rate is None
            assert agg.mean_return is None
        else:
            hits = sum(1 for r in rates if r > 0)
            with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
                expected_hit = +Decimal(hits) / Decimal(count)
            assert agg.directional_hit_rate == expected_hit
            if count >= 3:
                assert agg.flat_count == 1
                assert agg.up_count == count - 1
        mixed = _aggregate_group(
            group="MIXED", horizon=1, rates=rates, incomplete_count=0,
        )
        assert mixed.directional_hit_rate is None
        assert mixed.sample_status == status


def test_horizon_bounds_are_observation_steps_not_calendar():
    closes = [str(100 + i) for i in range(85)]
    rows = _series(85, closes=closes)
    result = _stats(rows)
    cutoff = next(
        c for c in result.scored_cutoffs
        if all(h.complete for h in c.horizons)
    )
    replay = replay_reference_history(
        rows, identity=APPLE, latest_allowed_date=LATEST_ALLOWED,
    )
    dates = [p.evaluation_date for p in replay.points]
    idx = dates.index(cutoff.evaluation_date)
    entry = rows[idx].close
    for horizon in FORWARD_HORIZONS:
        future = rows[idx + horizon].close
        with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
            expected = +(future - entry) / entry
        outcome = next(h for h in cutoff.horizons if h.horizon == horizon)
        assert outcome.complete is True
        assert outcome.close_change_rate == expected
        calendar_gap = (rows[idx + horizon].session_date - cutoff.evaluation_date).days
        assert calendar_gap >= horizon


def test_incomplete_and_zero_sample_stats_are_null():
    rows = _series(62)
    result = _stats(rows)
    assert result.successful_scored_cutoff_count == 3
    assert "INCOMPLETE_FORWARD_SAMPLES_PRESENT" in result.findings
    by = stats_by_group_horizon(result)

    h20 = by[("MIXED", 20)]
    assert h20.sample_count == 0
    assert h20.incomplete_count == 3
    assert h20.sample_status == "NO_SAMPLES"
    assert h20.mean_return is None
    assert h20.median_return is None
    assert h20.directional_hit_rate is None
    assert h20.up_count == h20.down_count == h20.flat_count == 0
    assert h20.low_sample is False

    h1 = by[("MIXED", 1)]
    assert h1.incomplete_count == 1
    assert h1.sample_count == 2
    assert h1.sample_count + h1.incomplete_count == 3
    assert h1.sample_status == "LOW_SAMPLE"

    up1 = by[("UPWARD_BIAS", 1)]
    assert up1.sample_count == 0
    assert up1.sample_status == "NO_SAMPLES"
    assert up1.mean_return is None
    assert up1.directional_hit_rate is None


def test_empty_input_and_undersized_series_contracts():
    empty = _stats([])
    assert empty.status == "REFERENCE_BACKTEST_STATS_OK"
    assert empty.successful_scored_cutoff_count == 0
    assert empty.scored_cutoffs == ()
    assert "EMPTY_INPUT" in empty.findings
    assert "NO_SCORED_CUTOFFS" in empty.findings
    by_empty = stats_by_group_horizon(empty)
    for horizon in FORWARD_HORIZONS:
        for group in ("UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED", "ALL_SCORED"):
            s = by_empty[(group, horizon)]
            assert s.sample_status == "NO_SAMPLES"
            assert s.incomplete_count == 0

    undersized = _stats(_series(59))
    assert undersized.status == "REFERENCE_BACKTEST_STATS_OK"
    assert undersized.successful_scored_cutoff_count == 0
    assert undersized.scored_cutoffs == ()
    assert "EMPTY_INPUT" not in undersized.findings
    assert "NO_SCORED_CUTOFFS" in undersized.findings
    by_59 = stats_by_group_horizon(undersized)
    for horizon in FORWARD_HORIZONS:
        assert by_59[("ALL_SCORED", horizon)].sample_status == "NO_SAMPLES"


def test_zero_scored_and_incomplete_only_contracts():
    # 60 flat bars → one MIXED scored cutoff at the end; all horizons incomplete.
    rows = _series(60)
    result = _stats(rows)
    assert result.status == "REFERENCE_BACKTEST_STATS_OK"
    assert result.successful_scored_cutoff_count == 1
    assert result.scored_cutoffs[0].bias_status == "MIXED"
    assert "INCOMPLETE_FORWARD_SAMPLES_PRESENT" in result.findings
    by = stats_by_group_horizon(result)
    for horizon in FORWARD_HORIZONS:
        mixed = by[("MIXED", horizon)]
        assert mixed.sample_count == 0
        assert mixed.incomplete_count == 1
        assert mixed.sample_status == "NO_SAMPLES"
        assert mixed.mean_return is None
        assert mixed.directional_hit_rate is None
        assert by[("ALL_SCORED", horizon)].incomplete_count == 1


def test_completed_strips_contradictory_forward_deferrals():
    result = _stats(_series(62))
    assert result.status == "REFERENCE_BACKTEST_STATS_OK"
    assert "FORWARD_RETURNS_NOT_COMPUTED" not in result.blockers
    assert "FORWARD_RETURNS_DEFERRED_TO_SIG03C" not in result.findings
    # Quality / safety blockers remain.
    assert "REFERENCE_ONLY" in result.blockers
    assert "RETROSPECTIVE_REPLAY_ONLY" in result.blockers
    assert "TRADING_DAY_COMPLETENESS_UNVERIFIED" in result.blockers


def test_invalid_series_keeps_deferral_markers():
    dup = _series(62) + [replace(_series(62)[-1])]
    result = _stats(dup, identity=SAMSUNG)
    assert result.status == "INVALID_SERIES"
    assert result.scored_cutoffs == ()
    assert "FORWARD_RETURNS_DEFERRED_TO_SIG03C" in result.findings
    assert "FORWARD_RETURNS_NOT_COMPUTED" in result.blockers
    by = stats_by_group_horizon(result)
    for horizon in FORWARD_HORIZONS:
        for group in ("UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED", "ALL_SCORED"):
            s = by[(group, horizon)]
            assert s.sample_status == "NO_SAMPLES"
            assert s.mean_return is None


def test_median_mean_decimal_half_even():
    base = _series(64, close="100")
    overrides = {60: "100", 61: "110", 62: "105", 63: "100"}
    for idx, close in overrides.items():
        base[idx] = replace(
            base[idx],
            close=Decimal(close),
            open=Decimal(close),
            high=Decimal(close) + Decimal("1"),
            low=Decimal(close) - Decimal("1"),
        )
    result = _stats(base)
    by = stats_by_group_horizon(result)
    mixed1 = by[("MIXED", 1)]
    rates = [
        h.close_change_rate
        for c in result.scored_cutoffs
        for h in c.horizons
        if h.horizon == 1 and h.complete and c.bias_status == "MIXED"
    ]
    assert rates
    assert mixed1.sample_count == len(rates)
    ordered = sorted(rates)
    n = len(ordered)
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        if n % 2 == 1:
            expected_med = +ordered[n // 2]
        else:
            expected_med = +(ordered[n // 2 - 1] + ordered[n // 2]) / Decimal(2)
        expected_mean = +sum(rates, Decimal(0)) / Decimal(n)
    assert mixed1.median_return == expected_med
    assert mixed1.mean_return == expected_mean


def test_comparison_stats_vs_all_scored_same_horizon():
    closes = [str(150 + (i % 7)) for i in range(90)]
    rows = _series(90, closes=closes)
    result = _stats(rows)
    by = stats_by_group_horizon(result)
    for horizon in FORWARD_HORIZONS:
        all_s = by[("ALL_SCORED", horizon)]
        parts = [
            by[("UPWARD_BIAS", horizon)],
            by[("DOWNWARD_BIAS", horizon)],
            by[("MIXED", horizon)],
        ]
        assert all_s.sample_count == sum(p.sample_count for p in parts)
        assert all_s.incomplete_count == sum(p.incomplete_count for p in parts)
        assert all_s.up_count == sum(p.up_count for p in parts)
        assert all_s.down_count == sum(p.down_count for p in parts)
        assert all_s.flat_count == sum(p.flat_count for p in parts)
        assert all_s.directional_hit_rate is None


def test_future_price_changes_leave_prior_assessments_unchanged():
    base = _series(70, closes=[str(100 + i) for i in range(70)])
    first = _stats(base[:65])
    extended = list(base)
    for i in range(65, 70):
        bumped = Decimal(extended[i].close) + Decimal("50")
        extended[i] = replace(
            extended[i],
            close=bumped,
            open=bumped,
            high=bumped + Decimal("1"),
            low=bumped - Decimal("1"),
        )
    second = _stats(extended)

    prior_dates = {c.evaluation_date for c in first.scored_cutoffs}
    first_map = {c.evaluation_date: c for c in first.scored_cutoffs}
    for cutoff in second.scored_cutoffs:
        if cutoff.evaluation_date not in prior_dates:
            continue
        older = first_map[cutoff.evaluation_date]
        assert cutoff.bias_status == older.bias_status
        assert cutoff.up_score == older.up_score
        assert cutoff.down_score == older.down_score
        start = cutoff.evaluation_date - timedelta(days=89)
        window = [
            b for b in extended
            if start <= b.session_date <= cutoff.evaluation_date
        ]
        direct = assess_reference_trend(
            window, latest_allowed_date=cutoff.evaluation_date,
        )
        assert cutoff.bias_status == direct.status
        assert cutoff.up_score == direct.up_score
        assert cutoff.down_score == direct.down_score


def test_input_bound_matches_sig03b_max():
    assert MAX_INPUT_BARS == 120
    with pytest.raises(BacktestStatsError, match="SIG03C_INPUT_TOO_LARGE"):
        compute_reference_backtest_stats(
            _series(MAX_INPUT_BARS + 1),
            identity=APPLE,
            latest_allowed_date=LATEST_ALLOWED,
        )


def test_low_sample_finding_and_no_significance_claim():
    # 62 flat bars → MIXED h1 has exactly 2 complete samples (< threshold).
    rows = _series(62)
    result = _stats(rows)
    by = stats_by_group_horizon(result)
    short = by[("MIXED", 1)]
    assert short.sample_count == 2
    assert short.sample_status == "LOW_SAMPLE"
    assert short.low_sample is True
    assert 0 < short.sample_count < MIN_SAMPLE_THRESHOLD
    assert "LOW_SAMPLE" in result.findings
    assert result.min_sample_threshold == MIN_SAMPLE_THRESHOLD
    assert result.statistical_significance_claimed is False
    assert result.strategy_validation_success_claimed is False


def test_analysis_gate_cannot_authorize(monkeypatch):
    import app.reference_backtest_stats as mod

    monkeypatch.setattr(mod, "analysis_eligible", lambda **_: True)
    with pytest.raises(BacktestStatsError, match="SIG03C_ANALYSIS_GATE_BROKEN"):
        compute_reference_backtest_stats(
            _series(62), identity=APPLE, latest_allowed_date=LATEST_ALLOWED,
        )


def test_replay_scores_match_embedded_scored_cutoffs():
    closes = [str(180 + i) for i in range(75)]
    rows = _series(75, closes=closes)
    rows[-1] = replace(rows[-1], volume=350)
    result = _stats(rows)
    replay = replay_reference_history(
        rows, identity=APPLE, latest_allowed_date=LATEST_ALLOWED,
    )
    scored_points = [
        p for p in replay.points
        if p.status in ("UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED")
    ]
    assert len(scored_points) == result.successful_scored_cutoff_count
    for point, cutoff in zip(scored_points, result.scored_cutoffs):
        assert cutoff.evaluation_date == point.evaluation_date
        assert cutoff.bias_status == point.status
        assert cutoff.up_score == point.up_score
        assert cutoff.down_score == point.down_score
