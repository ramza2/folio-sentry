"""SIG02A: explainable, offline reference trend assessment, not trade signals.

This deliberately consumes the original validated reference observations, not
caller-supplied scores, evidence flags, or UI values. No API, DB, order,
notification, or promotion path. All live trade decisions remain blocked.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, Context, ROUND_HALF_EVEN, localcontext
from typing import Literal, Sequence

from app.price_quality import UnverifiedPriceBar, analysis_eligible
from app.reference_indicators import calculate_reference_indicators

POLICY_VERSION = "SIG02A_REFERENCE_V1"
MIN_ROWS = 60
MAX_CALENDAR_LAG = 5  # coarse stale heuristic, not exchange-calendar evidence
THRESHOLD = 4
Direction = Literal["UP", "DOWN", "NEUTRAL"]
Assessment = Literal["UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED", "INSUFFICIENT_DATA", "STALE_REFERENCE"]


@dataclass(frozen=True)
class Reason:
    code: str
    direction: Direction
    weight: int
    family: str


@dataclass(frozen=True)
class ReferenceAssessment:
    status: Assessment
    session_date: date | None
    input_rows: int
    up_score: int | None
    down_score: int | None
    reasons: tuple[Reason, ...]
    cautions: tuple[str, ...]
    blockers: tuple[str, ...]
    policy_version: Literal["SIG02A_REFERENCE_V1"] = POLICY_VERSION
    reference_only: Literal[True] = True
    analysis_eligible: Literal[False] = False
    signal_eligible: Literal[False] = False
    trade_signal: None = None
    alert_allowed: Literal[False] = False


QUALITY_BLOCKERS = (
    "REFERENCE_ONLY",
    "FINALITY_UNVERIFIED",
    "SESSION_COVERAGE_UNVERIFIED",
    "CORPORATE_ACTIONS_UNVERIFIED",
    "SIGNAL_POLICY_NOT_APPROVED",
)


def assess_reference_trend(
    bars: Sequence[UnverifiedPriceBar], *, latest_allowed_date: date,
) -> ReferenceAssessment:
    """Assess latest observed row only; periods count rows, not trading days.

    Scores are uncalibrated deterministic rule counts, NOT probabilities,
    investment recommendations or backtested returns. Require 60 observations
    and all required latest fields. Staleness is a conservative calendar-age
    heuristic; it cannot establish trading-session completeness.
    """
    rows = tuple(bars)
    series = calculate_reference_indicators(rows, latest_allowed_date=latest_allowed_date)
    p = series.latest
    blockers = QUALITY_BLOCKERS
    if p is not None:
        row = rows[-1]
        # Keep the existing strict gate in the decision path. Even future
        # eligibility-policy changes cannot implicitly enable this strategy.
        if not analysis_eligible(quality_status=row.quality_status,
                                 is_final=row.is_final,
                                 source_observed_at=row.source_observed_at):
            blockers += ("ANALYSIS_ELIGIBILITY_BLOCKED",)
    required = () if p is None else (
        p.sma5, p.sma20, p.sma60, p.rsi14, p.macd_histogram,
        p.bollinger_middle20, p.bollinger_upper20, p.bollinger_lower20,
        p.volume_ratio20, p.sma5_20_cross,
    )
    if p is None or len(rows) < MIN_ROWS or any(v is None for v in required):
        return ReferenceAssessment(
            "INSUFFICIENT_DATA", p.session_date if p else None, len(rows),
            None, None, (), (), blockers + ("INDICATOR_INPUT_INSUFFICIENT",),
        )
    if (latest_allowed_date - p.session_date).days > MAX_CALENDAR_LAG:
        return ReferenceAssessment(
            "STALE_REFERENCE", p.session_date, len(rows), None, None, (), (),
            blockers + ("REFERENCE_CALENDAR_LAG_EXCEEDED",),
        )

    reasons: list[Reason] = []
    cautions: list[str] = []
    close = rows[-1].close
    previous = rows[-2].close

    def vote(code: str, direction: Direction, weight: int, family: str):
        reasons.append(Reason(code, direction, weight, family))

    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        # Trend and cross are related, so they count as one evidence family.
        if p.sma5 > p.sma20 > p.sma60:
            vote("MA_BULLISH_ALIGNMENT", "UP", 2, "TREND")
        elif p.sma5 < p.sma20 < p.sma60:
            vote("MA_BEARISH_ALIGNMENT", "DOWN", 2, "TREND")
        else:
            vote("MA_NO_STRICT_ALIGNMENT", "NEUTRAL", 0, "TREND")
        if p.sma5_20_cross == "UP":
            vote("MA5_20_UP_CROSS", "UP", 2, "TREND")
        elif p.sma5_20_cross == "DOWN":
            vote("MA5_20_DOWN_CROSS", "DOWN", 2, "TREND")

        if p.macd_histogram > 0:
            vote("MACD_ABOVE_SIGNAL", "UP", 1, "MOMENTUM")
        elif p.macd_histogram < 0:
            vote("MACD_BELOW_SIGNAL", "DOWN", 1, "MOMENTUM")

        # Extreme RSI is a caution, not an automatic reversal or trade.
        if p.rsi14 >= 70:
            cautions.append("RSI_HIGH")
        elif p.rsi14 <= 30:
            cautions.append("RSI_LOW")
        elif p.rsi14 > 50:
            vote("RSI_UPPER_MID_RANGE", "UP", 1, "MOMENTUM")
        elif p.rsi14 < 50:
            vote("RSI_LOWER_MID_RANGE", "DOWN", 1, "MOMENTUM")

        if close > p.bollinger_upper20:
            cautions.append("CLOSE_ABOVE_BOLLINGER")
        elif close < p.bollinger_lower20:
            cautions.append("CLOSE_BELOW_BOLLINGER")
        elif close > p.bollinger_middle20:
            vote("CLOSE_ABOVE_BOLLINGER_MIDDLE", "UP", 1, "PRICE_POSITION")
        elif close < p.bollinger_middle20:
            vote("CLOSE_BELOW_BOLLINGER_MIDDLE", "DOWN", 1, "PRICE_POSITION")

        # Volume alone has no direction; inclusive 20-row average from SIG01.
        if p.volume_ratio20 >= Decimal("1.5"):
            if close > previous:
                vote("HIGH_VOLUME_UP_CLOSE", "UP", 1, "VOLUME")
            elif close < previous:
                vote("HIGH_VOLUME_DOWN_CLOSE", "DOWN", 1, "VOLUME")

    up = sum(r.weight for r in reasons if r.direction == "UP")
    down = sum(r.weight for r in reasons if r.direction == "DOWN")
    families = {d: {r.family for r in reasons if r.direction == d and r.weight > 0}
                for d in ("UP", "DOWN")}
    # Require a margin of 2 and >=2 distinct families; these are initial
    # research defaults, not statistically calibrated or approved thresholds.
    status: Assessment = "MIXED"
    if up >= THRESHOLD and up - down >= 2 and len(families["UP"]) >= 2:
        status = "UPWARD_BIAS"
    elif down >= THRESHOLD and down - up >= 2 and len(families["DOWN"]) >= 2:
        status = "DOWNWARD_BIAS"
    return ReferenceAssessment(
        status, p.session_date, len(rows), up, down,
        tuple(reasons), tuple(cautions), blockers,
    )
