"""Synthetic SIG02A tests. No actual prices, KIS, DB, or alert delivery."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext

import pytest

from app.price_quality import UnverifiedPriceBar
from app.reference_indicators import IndicatorError
from app.reference_strategy import assess_reference_trend, QUALITY_BLOCKERS


def bars(closes, volumes=None):
    rows = []
    day = date(2026, 7, 1)
    for i, value in enumerate(closes):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        v = Decimal(value)
        rows.append(UnverifiedPriceBar(
            session_date=day, price_basis="RAW", open=v, high=v+1,
            low=v-1, close=v, volume=volumes[i] if volumes is not None else 100,
            fetched_at=datetime.combine(day+timedelta(days=1),
                                        datetime.min.time(), tzinfo=timezone.utc),
        ))
        day += timedelta(days=1)
    return rows


def assess(rows, **kwargs):
    result = assess_reference_trend(rows, latest_allowed_date=kwargs.get(
        "latest_allowed_date", rows[-1].session_date if rows else date(2026, 11, 27)))
    assert result.reference_only is True
    assert result.analysis_eligible is False
    assert result.signal_eligible is False
    assert result.trade_signal is None
    assert result.alert_allowed is False
    assert set(QUALITY_BLOCKERS) <= set(result.blockers)
    return result


def test_flat_mixed_and_zero_scores():
    result = assess(bars([100]*60))
    assert result.status == "MIXED"
    assert result.up_score == result.down_score == 0
    assert "ANALYSIS_ELIGIBILITY_BLOCKED" in result.blockers


@pytest.mark.parametrize("n", [0, 1, 20, 34, 59])
def test_warmup_no_partial_score(n):
    result = assess(bars([100]*n))
    assert result.status == "INSUFFICIENT_DATA"
    assert result.up_score is result.down_score is None
    assert result.reasons == ()


def test_zero_volume_average_blocks():
    result = assess(bars([100]*60, [0]*60))
    assert result.status == "INSUFFICIENT_DATA"


def test_calendar_lag_boundary():
    rows = bars([100]*60)
    end = rows[-1].session_date
    assert assess(rows, latest_allowed_date=end+timedelta(days=5)).status == "MIXED"
    result = assess(rows, latest_allowed_date=end+timedelta(days=6))
    assert result.status == "STALE_REFERENCE"
    assert result.up_score is None
    assert "REFERENCE_CALENDAR_LAG_EXCEEDED" in result.blockers


@pytest.mark.parametrize("direction", [1, -1])
def test_directional_volume_trend_and_rsi_caution(direction):
    # Near-linear trend; a large final volume confirms direction, RSI
    # extremes remain caution only. The scores cannot enable trade signals.
    rows = bars([200+direction*i for i in range(65)], [100]*64+[300])
    r = assess(rows)
    vote_codes = {reason.code for reason in r.reasons}
    if direction > 0:
        assert r.status == "UPWARD_BIAS"
        assert r.up_score >= 4 and r.up_score-r.down_score >= 2
        assert "MA_BULLISH_ALIGNMENT" in vote_codes
        assert "HIGH_VOLUME_UP_CLOSE" in vote_codes
        assert "RSI_HIGH" in r.cautions
    else:
        assert r.status == "DOWNWARD_BIAS"
        assert r.down_score >= 4 and r.down_score-r.up_score >= 2
        assert "MA_BEARISH_ALIGNMENT" in vote_codes
        assert "HIGH_VOLUME_DOWN_CLOSE" in vote_codes
        assert "RSI_LOW" in r.cautions


def test_no_direction_from_volume_alone():
    r = assess(bars([100]*60, [100]*59+[400]))
    assert r.status == "MIXED"
    assert r.up_score == r.down_score == 0


def test_invalid_duplicate_future_and_quality_rejected():
    rows = bars([100]*60)
    with pytest.raises(IndicatorError):
        assess(rows+[rows[-1]])
    with pytest.raises(IndicatorError):
        assess(rows, latest_allowed_date=rows[-2].session_date)
    with pytest.raises(IndicatorError):
        assess(rows[:-1]+[replace(rows[-1], is_final=True)])
    with pytest.raises(IndicatorError):
        assess(rows[:-1]+[replace(rows[-1], close=Decimal("NaN"))])


def test_deterministic_under_context_changes():
    rows = bars([200+i for i in range(65)], [100]*64+[300])
    expected = assess(rows)
    with localcontext() as ctx:
        ctx.prec = 6
        assert assess(rows) == expected


def test_existing_gate_cannot_be_overridden(monkeypatch):
    import app.reference_strategy as strategy
    monkeypatch.setattr(strategy, "analysis_eligible", lambda **_: True)
    r = assess(bars([200+i for i in range(65)], [100]*64+[300]))
    assert r.status == "UPWARD_BIAS"
    assert "SIGNAL_POLICY_NOT_APPROVED" in r.blockers
    assert "FINALITY_UNVERIFIED" in r.blockers
