"""Fixed-clock synthetic SIG03C tests. No KIS, DB, clock, alerts, or fills."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

import pytest

from app.market_data import InstrumentIdentity
from app.price_quality import UnverifiedPriceBar
from app.reference_backtest_stats import (
    FORWARD_HORIZONS,
    MAX_INPUT_BARS,
    MIN_SAMPLE_THRESHOLD,
    POLICY_VERSION,
    QUALITY_BLOCKERS,
    BacktestStatsError,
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
    return result


def test_flat_series_up_down_flat_counts_and_mixed_hit_null():
    # Flat closes → MIXED scores once warm; all complete horizons flat.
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
        # Directional groups empty on flat MIXED-only series.
        assert up_g.sample_count == 0 and up_g.mean_return is None
        assert down_g.sample_count == 0 and down_g.directional_hit_rate is None
        assert mixed.directional_hit_rate is None
        assert all_scored.directional_hit_rate is None
        if mixed.sample_count:
            assert mixed.flat_count == mixed.sample_count
            assert mixed.up_count == 0 and mixed.down_count == 0
            assert mixed.mean_return == Decimal(0)
            assert mixed.median_return == Decimal(0)
            assert all_scored.sample_count == mixed.sample_count


def test_horizon_bounds_are_observation_steps_not_calendar():
    closes = [str(100 + i) for i in range(85)]
    rows = _series(85, closes=closes)
    result = _stats(rows)
    # Pick an early scored cutoff that still has +20 observations ahead.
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
        # Observation step ≠ calendar-day delta for weekends in between.
        calendar_gap = (rows[idx + horizon].session_date - cutoff.evaluation_date).days
        assert calendar_gap >= horizon


def test_incomplete_and_zero_sample_stats_are_null():
    # Exactly 62 bars → scored cutoffs near the end lack +20 (and often +10).
    rows = _series(62)
    result = _stats(rows)
    assert result.successful_scored_cutoff_count == 3
    by = stats_by_group_horizon(result)

    h20 = by[("MIXED", 20)]
    assert h20.sample_count == 0
    assert h20.incomplete_count == 3
    assert h20.mean_return is None
    assert h20.median_return is None
    assert h20.directional_hit_rate is None
    assert h20.up_count == h20.down_count == h20.flat_count == 0
    assert h20.low_sample is False  # zero samples → not LOW_SAMPLE

    h1 = by[("MIXED", 1)]
    # Last scored cutoff lacks +1; earlier two may be complete.
    assert h1.incomplete_count >= 1
    assert h1.sample_count + h1.incomplete_count == 3

    # Empty UPWARD group always null.
    up1 = by[("UPWARD_BIAS", 1)]
    assert up1.sample_count == 0
    assert up1.mean_return is None
    assert up1.directional_hit_rate is None


def test_median_mean_decimal_half_even():
    # Construct four complete MIXED samples at horizon 1 with known rates.
    # Use flat warm-up then controlled last moves so SIG02 stays MIXED.
    base = _series(64, close="100")
    # Mutate the final four closes after a long flat stretch.
    # Indices 60..63 are the last four bars (0-based).
    overrides = {
        60: "100",
        61: "110",   # +10% from 100 if entry at 60 → but each cutoff uses own entry
        62: "105",
        63: "100",
    }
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
    # Collect complete rates and recompute median independently.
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
    assert isinstance(mixed1.mean_return, Decimal)
    assert isinstance(mixed1.median_return, Decimal)


def test_upward_downward_hit_rate_includes_flat_in_denominator():
    # Strong uptrend → UPWARD_BIAS; append flat / down futures for hit math.
    closes = [str(200 + i) for i in range(80)]
    rows = _series(80, closes=closes)
    rows[-1] = replace(rows[-1], volume=400)
    result = _stats(rows)
    by = stats_by_group_horizon(result)
    # Prefer a horizon that has UPWARD samples.
    upward_stats = [by[("UPWARD_BIAS", h)] for h in FORWARD_HORIZONS]
    if any(s.sample_count for s in upward_stats):
        chosen = next(s for s in upward_stats if s.sample_count)
        assert chosen.directional_hit_rate is not None
        with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
            expected = +Decimal(chosen.up_count) / Decimal(chosen.sample_count)
        assert chosen.directional_hit_rate == expected
        assert (
            chosen.up_count + chosen.down_count + chosen.flat_count
            == chosen.sample_count
        )
    # MIXED hit rate always null when samples exist or not.
    for horizon in FORWARD_HORIZONS:
        assert by[("MIXED", horizon)].directional_hit_rate is None
        assert by[("ALL_SCORED", horizon)].directional_hit_rate is None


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


def test_invalid_series_fail_closed():
    dup = _series(62)
    dup = dup + [replace(dup[-1])]
    result = _stats(dup, identity=SAMSUNG)
    assert result.status == "INVALID_SERIES"
    assert result.replay_status == "INVALID_SERIES"
    assert result.scored_cutoffs == ()
    assert result.successful_scored_cutoff_count == 0
    by = stats_by_group_horizon(result)
    for horizon in FORWARD_HORIZONS:
        for group in ("UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED", "ALL_SCORED"):
            s = by[(group, horizon)]
            assert s.sample_count == 0
            assert s.mean_return is None
            assert s.median_return is None
            assert s.directional_hit_rate is None


def test_future_price_changes_leave_prior_assessments_unchanged():
    base = _series(70, closes=[str(100 + i) for i in range(70)])
    first = _stats(base[:65])
    # Mutate only bars after the first run's last evaluation date.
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

    # Prior scored cutoffs keep identical bias/scores (evaluation isolation).
    prior_dates = {c.evaluation_date for c in first.scored_cutoffs}
    first_map = {c.evaluation_date: c for c in first.scored_cutoffs}
    for cutoff in second.scored_cutoffs:
        if cutoff.evaluation_date not in prior_dates:
            continue
        older = first_map[cutoff.evaluation_date]
        assert cutoff.bias_status == older.bias_status
        assert cutoff.up_score == older.up_score
        assert cutoff.down_score == older.down_score
        # Fresh replay must still match direct SIG02A at that cutoff.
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


def test_low_sample_warning_when_below_threshold():
    rows = _series(82)
    result = _stats(rows)
    by = stats_by_group_horizon(result)
    # Flat MIXED series yields few complete samples at short horizons.
    short = by[("MIXED", 1)]
    if 0 < short.sample_count < MIN_SAMPLE_THRESHOLD:
        assert short.low_sample is True
        assert "LOW_SAMPLE" in result.findings
    # Documented threshold is exposed on the result.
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
    """No forged assessments: scored cutoffs mirror a fresh SIG03B replay."""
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
