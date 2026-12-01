"""Owner-only stored reference history. No KIS I/O, writes, or finality claims."""
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import os
from typing import Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_engine
from app.market_data import InstrumentIdentity, MarketDataContractError
from app.portfolio_api import error
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_models import PriceBar
from app.price_quality import UnverifiedPriceBar
from app.reference_indicators import calculate_reference_indicators, POLICY_VERSION, IndicatorError
from app.reference_strategy import (
    POLICY_VERSION as ASSESSMENT_POLICY_VERSION,
    assess_reference_trend,
)

router = APIRouter(prefix="/api/v1")


class StrictHistoryDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HistoryCapability(StrictHistoryDTO):
    reference_history_enabled: bool


class ReferenceHistoryBar(StrictHistoryDTO):
    session_date: date
    open: str
    high: str
    low: str
    close: str
    volume: str
    fetched_at: datetime
    is_final: Literal[False] = False


class ReferenceHistory(StrictHistoryDTO):
    tracked_id: UUID
    currency: Literal["KRW", "USD"]
    source: Literal["KIS"] = "KIS"
    price_basis: Literal["RAW"] = "RAW"
    quality_status: Literal["PARTIAL"] = "PARTIAL"
    status: Literal["STORED_REFERENCE", "EMPTY"]
    days: Literal[30, 90]
    start_date: date
    end_date: date
    stored_rows: int
    latest_session_date: date | None
    latest_receipt: datetime | None
    bars: list[ReferenceHistoryBar]


def enabled():
    return os.getenv("FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED") == "yes"


@router.get("/market-data/history-capabilities", response_model=HistoryCapability)
def history_capabilities():
    return {"reference_history_enabled": enabled()}


@router.get("/tracked/{tracked_id}/reference-history", response_model=ReferenceHistory)
def reference_history(tracked_id: UUID, days: int = 90):
    """Only stored RAW daily reference rows in the requested calendar window.

    Counts and latest receipt describe returned rows, not scheduler health,
    provider coverage, final settlement, or realtime market status.
    """
    if days not in (30, 90):
        return error(422, "MD07_HISTORY_RANGE_INVALID", "30일 또는 90일을 선택하세요.")
    if not enabled():
        return error(503, "MD07_HISTORY_DISABLED", "참고 일봉 차트가 아직 활성화되지 않았습니다.")
    try:
        with Session(get_engine()) as db:
            row = db.scalars(select(Instrument).join(
                TrackedInstrument, TrackedInstrument.instrument_id == Instrument.id
            ).where(TrackedInstrument.id == tracked_id,
                    Instrument.active.is_(True))).one_or_none()
            if row is None:
                return error(404, "TRACKED_NOT_FOUND", "등록 종목을 찾을 수 없습니다.")
            identity = InstrumentIdentity(row.market, row.exchange_mic,
                                          row.normalized_symbol, row.currency)
            now = datetime.now(timezone.utc)
            end = now.astimezone(identity.exchange_timezone).date() - timedelta(days=1)
            start = end - timedelta(days=days - 1)
            bars = db.scalars(select(PriceBar).where(
                PriceBar.instrument_id == row.id,
                PriceBar.timeframe == "1d", PriceBar.price_basis == "RAW",
                PriceBar.source == "KIS", PriceBar.quality_status == "PARTIAL",
                PriceBar.is_final.is_(False), PriceBar.source_observed_at.is_(None),
                PriceBar.session_date >= start, PriceBar.session_date <= end,
            ).order_by(PriceBar.session_date).limit(days)).all()
            values = []
            for bar in bars:
                fetched = bar.fetched_at
                # SQLite synthetic tests use naive UTC; production uses timestamptz.
                if fetched.tzinfo is None or fetched.utcoffset() is None:
                    if db.bind.dialect.name != "sqlite":
                        raise ValueError("MD07_INVALID_RECEIPT")
                    fetched = fetched.replace(tzinfo=timezone.utc)
                fetched = fetched.astimezone(timezone.utc)
                if fetched > now + timedelta(seconds=5) or bar.session_date >= fetched.astimezone(identity.exchange_timezone).date():
                    raise ValueError("MD07_INVALID_RECEIPT")
                values.append({
                    "session_date": bar.session_date,
                    **{key: format(getattr(bar, key), "f") for key in ("open", "high", "low", "close", "volume")},
                    "fetched_at": fetched, "is_final": False,
                })
            return {
                "tracked_id": tracked_id, "currency": identity.currency,
                "status": "STORED_REFERENCE" if values else "EMPTY",
                "days": days, "start_date": start, "end_date": end,
                "stored_rows": len(values),
                "latest_session_date": values[-1]["session_date"] if values else None,
                "latest_receipt": max(v["fetched_at"] for v in values) if values else None,
                "bars": values,
            }
    except MarketDataContractError:
        return error(422, "MD07_UNSUPPORTED_INSTRUMENT", "지원하지 않는 종목입니다.")
    except (SQLAlchemyError, ValueError):
        return error(503, "MD07_HISTORY_UNAVAILABLE", "저장된 참고 일봉을 확인할 수 없습니다.")


def indicators_enabled():
    return enabled() and os.getenv("FOLIOSENTRY_SIG01_REFERENCE_INDICATORS_ENABLED") == "yes"


@router.get("/market-data/indicator-capabilities")
def indicator_capabilities():
    return {"reference_indicators_enabled": indicators_enabled()}


@router.get("/tracked/{tracked_id}/reference-indicators")
def reference_indicators(tracked_id: UUID, days: int = 90):
    """Single stored snapshot for candles and reference indicators.

    Compute on the same 90-calendar-day input for either display range.
    Never expose a signal-eligible result. No provider or storage writes.
    """
    if days not in (30, 90):
        return error(422, "SIG01_RANGE_INVALID", "30일 또는 90일을 선택하세요.")
    if not indicators_enabled():
        return error(503, "SIG01_DISABLED", "참고 기술적 지표가 아직 활성화되지 않았습니다.")
    history = reference_history(tracked_id, 90)
    if not isinstance(history, dict):
        return history
    try:
        rows = tuple(UnverifiedPriceBar(
            session_date=b["session_date"], price_basis="RAW",
            open=Decimal(b["open"]), high=Decimal(b["high"]),
            low=Decimal(b["low"]), close=Decimal(b["close"]),
            volume=int(b["volume"]), fetched_at=b["fetched_at"],
        ) for b in history["bars"])
        series = calculate_reference_indicators(rows, latest_allowed_date=history["end_date"])
        start = history["end_date"] - timedelta(days=days-1)
        bars = [b for b in history["bars"] if b["session_date"] >= start]
        points = [
            {k: format(v, "f") if isinstance(v, Decimal) else v
             for k, v in asdict(p).items()}
            for p in series.points if p.session_date >= start
        ]
        visible = {
            **history, "days": days, "start_date": start, "bars": bars,
            "stored_rows": len(bars), "status": "STORED_REFERENCE" if bars else "EMPTY",
            "latest_session_date": bars[-1]["session_date"] if bars else None,
            "latest_receipt": max((b["fetched_at"] for b in bars), default=None),
        }
        # Apply the existing history contract even though this route has an envelope.
        return {
            "history": ReferenceHistory.model_validate(visible),
            "policy_version": POLICY_VERSION,
            "reference_only": True, "analysis_eligible": False, "signal_eligible": False,
            "coverage_verified": False, "finality_verified": False,
            "corporate_actions_verified": False,
            "input_rows": len(rows), "input_start_date": history["start_date"],
            "points": points,
        }
    except (IndicatorError, ValueError, ArithmeticError, TypeError):
        return error(503, "SIG01_UNAVAILABLE", "저장된 참고 일봉의 기술적 지표를 계산할 수 없습니다.")


def assessment_enabled():
    return enabled() and os.getenv("FOLIOSENTRY_SIG02_REFERENCE_ASSESSMENT_ENABLED") == "yes"


@router.get("/market-data/assessment-capabilities")
def assessment_capabilities():
    return {"reference_assessment_enabled": assessment_enabled()}


@router.get("/tracked/{tracked_id}/reference-assessment")
def reference_assessment(tracked_id: UUID):
    """Latest-bar reference trend assessment from the same 90-day stored snapshot.

    Scores are uncalibrated rule counts, never probabilities or trade advice.
    No provider calls, DB writes, alerts, or eligibility promotion.
    """
    if not assessment_enabled():
        return error(503, "SIG02_DISABLED", "참고 추세 평가가 아직 활성화되지 않았습니다.")
    history = reference_history(tracked_id, 90)
    if not isinstance(history, dict):
        return history
    try:
        rows = tuple(UnverifiedPriceBar(
            session_date=b["session_date"], price_basis="RAW",
            open=Decimal(b["open"]), high=Decimal(b["high"]),
            low=Decimal(b["low"]), close=Decimal(b["close"]),
            volume=int(b["volume"]), fetched_at=b["fetched_at"],
        ) for b in history["bars"])
        result = assess_reference_trend(rows, latest_allowed_date=history["end_date"])
        return {
            "tracked_id": tracked_id,
            "policy_version": ASSESSMENT_POLICY_VERSION,
            "reference_only": True,
            "analysis_eligible": False,
            "signal_eligible": False,
            "trade_signal": None,
            "alert_allowed": False,
            "coverage_verified": False,
            "finality_verified": False,
            "corporate_actions_verified": False,
            "status": result.status,
            "session_date": result.session_date,
            "end_date": history["end_date"],
            "input_rows": result.input_rows,
            "input_start_date": history["start_date"],
            "up_score": result.up_score,
            "down_score": result.down_score,
            "reasons": [
                {"code": r.code, "direction": r.direction,
                 "weight": r.weight, "family": r.family}
                for r in result.reasons
            ],
            "cautions": list(result.cautions),
            "blockers": list(result.blockers),
        }
    except (IndicatorError, ValueError, ArithmeticError, TypeError):
        return error(503, "SIG02_UNAVAILABLE", "저장된 참고 일봉의 추세 평가를 계산할 수 없습니다.")
