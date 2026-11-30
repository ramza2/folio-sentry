"""SIG01A: deterministic reference indicators, never trading signals.

Input is one instrument's chronological stored KIS RAW/PARTIAL daily series.
Caller must scope the instrument and supply the latest permitted local date.
Periods count observed rows, not attested trading sessions. Missing sessions,
corporate actions, coverage and finality are NOT established by this engine.
No DB, network, clock, API, persistence, or provider dependencies.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, Context, ROUND_HALF_EVEN, localcontext
from typing import Literal, Sequence

from app.price_quality import UnverifiedPriceBar, DECIMAL_LIMIT, VOLUME_LIMIT

D = Decimal
MAX_ROWS = 90
POLICY_VERSION = "SIG01A_REFERENCE_V1"
Cross = Literal["UP", "DOWN", "NONE"]


class IndicatorError(ValueError):
    """Static validation error; never includes prices or private values."""


@dataclass(frozen=True)
class IndicatorPoint:
    session_date: date
    sma5: Decimal | None
    sma20: Decimal | None
    sma60: Decimal | None
    ema12: Decimal | None
    ema26: Decimal | None
    rsi14: Decimal | None
    macd: Decimal | None
    macd_signal9: Decimal | None
    macd_histogram: Decimal | None
    bollinger_middle20: Decimal | None
    bollinger_upper20: Decimal | None
    bollinger_lower20: Decimal | None
    volume_sma20: Decimal | None
    volume_ratio20: Decimal | None
    sma5_20_cross: Cross | None


@dataclass(frozen=True)
class IndicatorSeries:
    points: tuple[IndicatorPoint, ...]
    policy_version: Literal["SIG01A_REFERENCE_V1"] = POLICY_VERSION
    reference_only: Literal[True] = True
    analysis_eligible: Literal[False] = False
    signal_eligible: Literal[False] = False
    coverage_verified: Literal[False] = False
    finality_verified: Literal[False] = False
    corporate_actions_verified: Literal[False] = False

    @property
    def latest(self) -> IndicatorPoint | None:
        return self.points[-1] if self.points else None


def _validate(bars: tuple[UnverifiedPriceBar, ...], latest_allowed_date: date) -> None:
    if type(latest_allowed_date) is not date or len(bars) > MAX_ROWS:
        raise IndicatorError("SIG01_INVALID_RANGE")
    previous = None
    for bar in bars:
        if not isinstance(bar, UnverifiedPriceBar) or (
            bar.source != "KIS" or bar.price_basis != "RAW" or
            bar.timeframe != "1d" or bar.quality_status != "PARTIAL" or
            bar.is_final is not False or bar.source_observed_at is not None
        ):
            raise IndicatorError("SIG01_REFERENCE_INPUT_REQUIRED")
        day = bar.session_date
        if (type(day) is not date or day > latest_allowed_date or day.weekday() >= 5
                or (previous is not None and day <= previous)):
            raise IndicatorError("SIG01_INVALID_SESSION_ORDER")
        prices = (bar.open, bar.high, bar.low, bar.close)
        if any(type(p) is not Decimal or not p.is_finite() or
               not 0 < p < DECIMAL_LIMIT or p.as_tuple().exponent < -8 for p in prices):
            raise IndicatorError("SIG01_INVALID_PRICE")
        if bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close):
            raise IndicatorError("SIG01_INVALID_OHLC")
        if type(bar.volume) is not int or not 0 <= bar.volume < VOLUME_LIMIT:
            raise IndicatorError("SIG01_INVALID_VOLUME")
        previous = day


def _mean(values: Sequence[Decimal]) -> Decimal:
    return sum(values, D(0)) / len(values)


def _sma(values: Sequence[Decimal], i: int, period: int) -> Decimal | None:
    if i + 1 < period:
        return None
    return _mean(values[i + 1 - period:i + 1])


def _ema(values: Sequence[Decimal], period: int) -> list[Decimal | None]:
    # First value is the SMA of period observations; no partial warm-up.
    result: list[Decimal | None] = [None] * len(values)
    if len(values) < period:
        return result
    current = _mean(values[:period])
    result[period - 1] = current
    alpha = D(2) / (period + 1)
    for i in range(period, len(values)):
        current += alpha * (values[i] - current)
        result[i] = current
    return result


def _rsi(values: Sequence[Decimal], period: int = 14) -> list[Decimal | None]:
    result: list[Decimal | None] = [None] * len(values)
    if len(values) <= period:
        return result
    changes = [b - a for a, b in zip(values, values[1:])]
    gains = [max(D(0), d) for d in changes]
    losses = [max(D(0), -d) for d in changes]
    gain, loss = _mean(gains[:period]), _mean(losses[:period])
    for i in range(period, len(values)):
        if i > period:
            gain = (gain * (period - 1) + gains[i - 1]) / period
            loss = (loss * (period - 1) + losses[i - 1]) / period
        # Explicit convention: flat input = 50, all gains = 100.
        result[i] = (D(50) if gain == loss == 0 else
                     D(100) if loss == 0 else D(100) * gain / (gain + loss))
    return result


def _cross(prev5, prev20, sma5, sma20) -> Cross | None:
    if any(v is None for v in (prev5, prev20, sma5, sma20)):
        return None
    if prev5 <= prev20 and sma5 > sma20:
        return "UP"
    if prev5 >= prev20 and sma5 < sma20:
        return "DOWN"
    return "NONE"


def calculate_reference_indicators(
    bars: Sequence[UnverifiedPriceBar], *, latest_allowed_date: date,
) -> IndicatorSeries:
    """One deterministic point per input row; unavailable values remain None.

    Fixed precision 50, ROUND_HALF_EVEN for intermediate calculations. No
    display rounding. Results are bounded-window estimates, especially EMA,
    RSI and MACD; longer histories/other seeds may differ. No interpolation,
    future data, resampling, signal generation or finality promotion.
    """
    rows = tuple(bars)
    _validate(rows, latest_allowed_date)
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        close = [b.close for b in rows]
        volume = [D(b.volume) for b in rows]
        ema12 = _ema(close, 12)
        ema26 = _ema(close, 26)
        rsi14 = _rsi(close)
        macd = [a - b if a is not None and b is not None else None
                for a, b in zip(ema12, ema26)]
        # MACD starts at observation 26; its 9-value EMA at observation 34.
        signal = [None] * min(25, len(rows)) + _ema(
            [v for v in macd if v is not None], 9)
        points = []
        prev5 = prev20 = None
        for i, row in enumerate(rows):
            s5, s20, s60 = (_sma(close, i, n) for n in (5, 20, 60))
            upper = lower = None
            if s20 is not None:
                # Population standard deviation, 2 sigma; no sample correction.
                variance = _mean([(v - s20) ** 2 for v in close[i - 19:i + 1]])
                spread = 2 * variance.sqrt()
                upper, lower = s20 + spread, s20 - spread
            v20 = _sma(volume, i, 20)
            # Compare current volume to the inclusive 20-observation average.
            ratio = volume[i] / v20 if v20 is not None and v20 > 0 else None
            histogram = (macd[i] - signal[i]
                         if macd[i] is not None and signal[i] is not None else None)
            points.append(IndicatorPoint(
                session_date=row.session_date, sma5=s5, sma20=s20, sma60=s60,
                ema12=ema12[i], ema26=ema26[i], rsi14=rsi14[i],
                macd=macd[i], macd_signal9=signal[i], macd_histogram=histogram,
                bollinger_middle20=s20, bollinger_upper20=upper, bollinger_lower20=lower,
                volume_sma20=v20, volume_ratio20=ratio,
                sma5_20_cross=_cross(prev5, prev20, s5, s20),
            ))
            prev5, prev20 = s5, s20
        return IndicatorSeries(tuple(points))
