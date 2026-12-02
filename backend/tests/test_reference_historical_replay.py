"""Fixed-clock synthetic SIG03B tests. No KIS, DB, clock, alerts, or returns."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.market_data import InstrumentIdentity
from app.price_quality import UnverifiedPriceBar
from app.reference_data_readiness import (
    MAX_CALENDAR_DAYS,
    diagnose_reference_data_readiness,
)
from app.reference_historical_replay import (
    MAX_INPUT_BARS,
    POLICY_VERSION,
    QUALITY_BLOCKERS,
    ReplayError,
    replay_reference_history,
)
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


def _replay(rows, identity=APPLE, **kwargs):
    result = replay_reference_history(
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
    assert result.forward_returns_computed is False
    assert result.policy_version == POLICY_VERSION
    assert set(QUALITY_BLOCKERS) <= set(result.blockers)
    assert "RETROSPECTIVE_REPLAY_NOT_CONTEMPORANEOUS" in result.findings
    assert "FORWARD_RETURNS_DEFERRED_TO_SIG03C" in result.findings
    for point in result.points:
        assert point.reference_only is True
        assert point.analysis_eligible is False
        assert point.signal_eligible is False
        assert point.trade_signal is None
        assert point.alert_allowed is False
        assert point.contemporaneous_availability_verified is False
        assert point.policy_version == POLICY_VERSION
        assert point.assessment_policy_version == "SIG02A_REFERENCE_V1"
        if point.status in ("INSUFFICIENT_DATA", "STALE_REFERENCE"):
            assert point.up_score is None and point.down_score is None
            assert point.reasons == ()
    return result


def test_flat_series_matches_sig03a_theoretical_and_sig02a_latest():
    rows = _series(62)
    readiness = diagnose_reference_data_readiness(
        rows, identity=APPLE, latest_allowed_date=LATEST_ALLOWED,
    )
    result = _replay(rows)
    assert result.status == "REFERENCE_REPLAY_OK"
    assert result.readiness_status == "REFERENCE_DIAGNOSTIC_OK"
    assert result.theoretical_evaluation_point_upper_bound == (
        readiness.theoretical_evaluation_point_upper_bound
    )
    assert readiness.actual_backtest_eligible_evaluation_points == 0
    assert result.successful_replay_count == 3  # cutoffs at rows 60..62
    assert len(result.points) == 62
    for point in result.points[:59]:
        assert point.status == "INSUFFICIENT_DATA"
        assert point.up_score is None
    scored = result.points[59:]
    assert len(scored) == 3
    assert all(p.status == "MIXED" and p.up_score == 0 and p.down_score == 0 for p in scored)

    cutoff = rows[-1].session_date
    start = cutoff - timedelta(days=MAX_CALENDAR_DAYS - 1)
    window = [b for b in rows if start <= b.session_date <= cutoff]
    direct = assess_reference_trend(window, latest_allowed_date=cutoff)
    last = result.points[-1]
    assert last.evaluation_date == cutoff
    assert last.status == direct.status
    assert last.input_count == direct.input_rows
    assert last.up_score == direct.up_score
    assert last.down_score == direct.down_score
    assert last.reasons == direct.reasons
    assert last.cautions == direct.cautions


def test_future_data_additions_do_not_alter_prior_evaluations():
    base = _series(65)
    first = _replay(base[:62])
    extended = _replay(base)
    # Shared cutoffs must be byte-for-byte identical in research fields.
    assert len(first.points) == 62
    for older, newer in zip(first.points, extended.points[:62]):
        assert older.evaluation_date == newer.evaluation_date
        assert older.status == newer.status
        assert older.input_count == newer.input_count
        assert older.up_score == newer.up_score
        assert older.down_score == newer.down_score
        assert older.reasons == newer.reasons
        assert older.cautions == newer.cautions
    # Later bars add new cutoffs without rewriting history.
    assert len(extended.points) == 65
    assert extended.successful_replay_count == first.successful_replay_count + 3


def test_rolling_window_drops_bars_outside_local_90d():
    # Long weekday series spanning >90 calendar days so early bars exit.
    count = 80
    assert count <= MAX_INPUT_BARS
    rows = _series(count)
    span_days = (rows[-1].session_date - rows[0].session_date).days + 1
    assert span_days > MAX_CALENDAR_DAYS
    result = _replay(rows)
    assert result.status == "REFERENCE_REPLAY_OK"
    last = result.points[-1]
    start = last.evaluation_date - timedelta(days=MAX_CALENDAR_DAYS - 1)
    assert rows[0].session_date < start
    assert last.input_count < count
    assert last.input_count == sum(
        1 for bar in rows if start <= bar.session_date <= last.evaluation_date
    )
    # Successful replay across rolling cutoffs can exceed the single-cutoff
    # SIG03A theoretical upper bound (different quantities by design).
    assert result.successful_replay_count > result.theoretical_evaluation_point_upper_bound
    assert result.successful_replay_count == sum(
        1 for p in result.points if p.status == "MIXED"
    )


def test_zero_volume_hides_scores_across_cutoffs():
    rows = _series(62, volume=0)
    result = _replay(rows)
    assert result.status == "REFERENCE_REPLAY_OK"
    assert result.readiness_status == "INSUFFICIENT_DATA"
    assert result.theoretical_evaluation_point_upper_bound == 3
    assert result.successful_replay_count == 0
    for point in result.points:
        assert point.status == "INSUFFICIENT_DATA"
        assert point.up_score is None and point.down_score is None


def test_duplicate_reverse_abnormal_fail_closed():
    dup = _series(62)
    dup = dup + [replace(dup[-1])]
    r_dup = _replay(dup)
    assert r_dup.status == "INVALID_SERIES"
    assert r_dup.points == ()
    assert r_dup.successful_replay_count == 0
    assert r_dup.theoretical_evaluation_point_upper_bound == 3

    rev = _series(62)
    earlier, later = rev[-2].session_date, rev[-1].session_date
    rev[-2] = replace(rev[-2], session_date=later)
    rev[-1] = replace(rev[-1], session_date=earlier)
    r_rev = _replay(rev)
    assert r_rev.status == "INVALID_SERIES"
    assert r_rev.points == ()
    assert r_rev.successful_replay_count == 0

    bad = _series(62)
    bad[10] = replace(
        bad[10],
        high=bad[10].close - Decimal("1"),
        low=bad[10].close - Decimal("2"),
    )
    r_bad = _replay(bad, identity=SAMSUNG)
    assert r_bad.status == "INVALID_SERIES"
    assert r_bad.points == ()
    assert r_bad.successful_replay_count == 0


def test_directional_replay_matches_direct_sig02a_at_each_scored_cutoff():
    # Near-linear uptrend so SIG02A yields UPWARD_BIAS once warm.
    closes = [str(200 + i) for i in range(65)]
    rows = _series(65, closes=closes)
    # Boost final volumes inside the series for volume confirmation at late cutoffs.
    rows[-1] = replace(rows[-1], volume=300)
    result = _replay(rows)
    assert result.successful_replay_count >= 1
    for point in result.points:
        if point.status not in ("UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED"):
            continue
        start = point.evaluation_date - timedelta(days=MAX_CALENDAR_DAYS - 1)
        window = [
            b for b in rows
            if start <= b.session_date <= point.evaluation_date
        ]
        direct = assess_reference_trend(
            window, latest_allowed_date=point.evaluation_date,
        )
        assert point.status == direct.status
        assert point.input_count == direct.input_rows
        assert point.up_score == direct.up_score
        assert point.down_score == direct.down_score
        assert point.reasons == direct.reasons
        assert point.cautions == direct.cautions


def test_input_bound_and_identity_gate():
    with pytest.raises(ReplayError, match="SIG03B_INPUT_TOO_LARGE"):
        replay_reference_history(
            _series(MAX_INPUT_BARS + 1),
            identity=APPLE,
            latest_allowed_date=LATEST_ALLOWED,
        )
    with pytest.raises(ReplayError, match="SIG03B_IDENTITY_INVALID"):
        replay_reference_history(
            _series(60),
            identity="not-an-identity",  # type: ignore[arg-type]
            latest_allowed_date=LATEST_ALLOWED,
        )


def test_analysis_gate_cannot_authorize(monkeypatch):
    import app.reference_historical_replay as replay_mod

    monkeypatch.setattr(replay_mod, "analysis_eligible", lambda **_: True)
    with pytest.raises(ReplayError, match="SIG03B_ANALYSIS_GATE_BROKEN"):
        replay_reference_history(
            _series(62), identity=APPLE, latest_allowed_date=LATEST_ALLOWED,
        )


def test_sig03a_actual_samples_remain_zero_after_replay():
    rows = _series(62)
    _replay(rows)
    readiness = diagnose_reference_data_readiness(
        rows, identity=APPLE, latest_allowed_date=LATEST_ALLOWED,
    )
    assert readiness.actual_backtest_eligible_evaluation_points == 0
    assert readiness.actual_forward_return_sample_counts == {
        1: 0, 5: 0, 10: 0, 20: 0,
    }
    assert "HISTORICAL_EVALUATION_ENGINE_PENDING" in readiness.blockers


def test_out_of_window_history_still_feeds_earlier_cutoffs():
    """Bars excluded from the series-cutoff SIG03A window still replay earlier."""
    recent = _ending_weekdays(LATEST_SESSION, 60)
    window_start = LATEST_ALLOWED - timedelta(days=MAX_CALENDAR_DAYS - 1)
    old_end = window_start - timedelta(days=1)
    while old_end.weekday() >= 5:
        old_end -= timedelta(days=1)
    older = _ending_weekdays(old_end, 10)
    rows = [_bar(day) for day in older + recent]
    readiness = diagnose_reference_data_readiness(
        rows, identity=SAMSUNG, latest_allowed_date=LATEST_ALLOWED,
    )
    assert readiness.out_of_window_excluded_count == 10
    assert readiness.valid_observation_count == 60
    assert readiness.theoretical_evaluation_point_upper_bound == 1

    result = _replay(rows, identity=SAMSUNG)
    assert result.status == "REFERENCE_REPLAY_OK"
    assert result.theoretical_evaluation_point_upper_bound == 1
    # Earlier cutoffs that include the older bars can score beyond the
    # single series-cutoff theoretical upper bound.
    assert result.successful_replay_count > result.theoretical_evaluation_point_upper_bound
    early = result.points[9]  # 10th older bar as cutoff → 10 inputs only
    assert early.evaluation_date == older[-1]
    assert early.input_count == 10
    assert early.status == "INSUFFICIENT_DATA"
    # Cutoff at end of older+enough recent for 60 in local window.
    mid = next(p for p in result.points if p.input_count >= 60)
    assert mid.status == "MIXED"
