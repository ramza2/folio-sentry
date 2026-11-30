"""SIG01A synthetic arithmetic and fail-closed contract; no KIS or live DB."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext

import pytest

from app.price_quality import UnverifiedPriceBar, analysis_eligible
from app.reference_indicators import (
    calculate_reference_indicators, IndicatorError, MAX_ROWS,
)

D = Decimal
CUTOFF = date(2026, 11, 30)


def bars(values, volumes=None):
    result = []
    day = date(2026, 6, 1)
    for i, value in enumerate(values):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        p = D(value)
        result.append(UnverifiedPriceBar(
            session_date=day, price_basis="RAW", open=p, high=p, low=p,
            close=p, volume=100 if volumes is None else volumes[i],
            fetched_at=datetime(2026, 11, 30, tzinfo=timezone.utc),
        ))
        day += timedelta(days=1)
    return tuple(result)


def calculate(data):
    return calculate_reference_indicators(data, latest_allowed_date=CUTOFF)


def approx(value, expected, tolerance="1e-35"):
    with localcontext() as ctx:
        ctx.prec = 50
        assert abs(value - D(expected)) <= D(tolerance)


def test_empty_and_no_eligibility_promotion():
    result = calculate(())
    assert result.latest is None and result.points == ()
    assert result.reference_only is True
    assert result.analysis_eligible is False and result.signal_eligible is False
    assert result.finality_verified is False and result.coverage_verified is False
    assert result.corporate_actions_verified is False
    assert analysis_eligible(quality_status="PARTIAL", is_final=False,
                             source_observed_at=None) is False


def test_warmup_boundaries_and_flat_market():
    points = calculate(bars(["100"] * 65)).points
    for key, minimum in (
        ("sma5", 5), ("sma20", 20), ("sma60", 60),
        ("ema12", 12), ("ema26", 26), ("rsi14", 15),
        ("macd", 26), ("macd_signal9", 34), ("macd_histogram", 34),
        ("bollinger_middle20", 20), ("bollinger_upper20", 20),
        ("bollinger_lower20", 20), ("volume_sma20", 20),
        ("volume_ratio20", 20), ("sma5_20_cross", 21),
    ):
        assert all(getattr(p, key) is None for p in points[:minimum-1]), key
        assert all(getattr(p, key) is not None for p in points[minimum-1:]), key
    p = points[-1]
    assert p.sma5 == p.sma20 == p.sma60 == p.ema12 == p.ema26 == 100
    assert p.rsi14 == 50
    assert p.macd == p.macd_signal9 == p.macd_histogram == 0
    assert p.bollinger_middle20 == p.bollinger_upper20 == p.bollinger_lower20 == 100
    assert p.volume_sma20 == 100 and p.volume_ratio20 == 1
    assert p.sma5_20_cross == "NONE"


def test_linear_rising_series_and_macd_seed():
    result = calculate(bars(range(1, 61)))
    p = result.latest
    assert p.sma5 == 58
    assert p.sma20 == D("50.5")
    assert p.sma60 == D("30.5")
    approx(p.ema12, "54.5")
    approx(p.ema26, "47.5")
    approx(p.macd, "7")
    approx(p.macd_signal9, "7")
    approx(p.macd_histogram, "0")
    assert p.rsi14 == 100
    with localcontext() as ctx:
        ctx.prec = 50
        # Variance of the integers 1..20 is (20**2 - 1) / 12.
        spread = D(2) * (D(399) / 12).sqrt()
        approx(p.bollinger_upper20, D("50.5") + spread)
        approx(p.bollinger_lower20, D("50.5") - spread)
    assert calculate(bars(range(60, 0, -1))).latest.rsi14 == 0


def test_wilder_rsi_seed_and_followup():
    # 7 gains of 1 and 7 losses of 1 => RSI 50; next gain 2.
    data = bars([100] + [101, 100] * 7 + [102])
    p = calculate(data).points
    assert p[14].rsi14 == 50
    # Smoothed gain=(0.5*13+2)/14, loss=(0.5*13)/14.
    with localcontext() as ctx:
        ctx.prec = 50
        approx(p[15].rsi14, D(100) * D("8.5") / 15)


def test_ema_recursive_non_linear_update():
    values = [100] * 26 + [126]
    p = calculate(bars(values)).latest
    assert p.ema12 == 104
    with localcontext() as ctx:
        ctx.prec = 50
        approx(p.ema26, D(100) + D(52) / 27)
        approx(p.macd, D(4) - D(52) / 27)
    assert p.macd_signal9 is None


def test_volume_ratio_inclusive_and_zero_denominator():
    p = calculate(bars([100] * 20, [100] * 19 + [300])).latest
    assert p.volume_sma20 == 110
    with localcontext() as ctx:
        ctx.prec = 50
        approx(p.volume_ratio20, D(30) / 11)
    p = calculate(bars([100] * 20, [0] * 20)).latest
    assert p.volume_sma20 == 0 and p.volume_ratio20 is None


def test_cross_is_event_not_trade_signal():
    points = calculate(bars([100] * 20 + [110] + [50] * 5)).points
    assert points[19].sma5_20_cross is None
    assert points[20].sma5_20_cross == "UP"
    assert sum(p.sma5_20_cross == "DOWN" for p in points) == 1
    assert calculate(bars([100] * 20 + [90])).latest.sma5_20_cross == "DOWN"


def test_prefix_invariance_and_context_independence():
    data = bars([100 + (i * 7 % 13) for i in range(70)])
    full = calculate(data)
    for n in (1, 14, 26, 34, 60, 69):
        assert calculate(data[:n]).points == full.points[:n]
    with localcontext() as ctx:
        ctx.prec = 6
        assert calculate(data) == full


@pytest.mark.parametrize("change", [
    {"source":"DEMO"}, {"price_basis":"ADJUSTED"}, {"quality_status":"VALID"},
    {"is_final":True}, {"timeframe":"1h"}, {"source_observed_at":datetime.now(timezone.utc)},
    {"close":D("NaN")}, {"close":D("Infinity")}, {"close":D("0")},
    {"close":D("10000000000000000")}, {"close":D("100.000000001")},
    {"high":D("99")}, {"volume":-1}, {"volume":True}, {"volume":10**28},
    {"session_date":date(2026, 12, 1)}, {"session_date":date(2026, 6, 6)},
])
def test_invalid_data_rejected(change):
    row = bars([100])[0]
    with pytest.raises(IndicatorError):
        calculate((replace(row, **change),))


def test_duplicate_reverse_future_and_bounds():
    a, b = bars([100,101])
    for data in ((a,a), (b,a), bars([100] * (MAX_ROWS+1))):
        with pytest.raises(IndicatorError):
            calculate(data)
    with pytest.raises(IndicatorError):
        calculate_reference_indicators((a,), latest_allowed_date=datetime.now(timezone.utc))
    # Sparse observations remain sparse: no fabricated intermediate bars.
    gap = replace(b, session_date=date(2026, 7, 1))
    result = calculate((a,gap))
    assert len(result.points) == 2
    assert result.latest.sma5 is None
    assert result.coverage_verified is False
