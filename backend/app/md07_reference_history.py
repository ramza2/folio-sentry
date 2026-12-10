"""Owner-only stored reference history. No KIS I/O, writes, or finality claims."""
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import os
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_engine
from app.market_data import InstrumentIdentity, MarketDataContractError
from app.portfolio_api import error
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_models import PriceBar
from app.price_quality import UnverifiedPriceBar
from app.reference_conflict_guard import begin_reference_snapshot, review_selected
from app.reference_backtest_stats import (
    COMPLETED_CONTRADICTIONS,
    MAX_INPUT_BARS as SIG03_MAX_INPUT_BARS,
    POLICY_VERSION as BACKTEST_STATS_POLICY_VERSION,
    BacktestStatsError,
    compute_reference_backtest_stats,
)
from app.reference_data_readiness import (
    POLICY_VERSION as READINESS_POLICY_VERSION,
    ReadinessError,
    diagnose_reference_data_readiness,
)
from app.reference_indicators import calculate_reference_indicators, POLICY_VERSION, IndicatorError
from app.reference_strategy import (
    POLICY_VERSION as ASSESSMENT_POLICY_VERSION,
    assess_reference_trend,
)

# SIG03A readiness codes that contradict a completed SIG03C/D research result.
READINESS_PRECOMPLETION = frozenset({"HISTORICAL_EVALUATION_ENGINE_PENDING"})
SIG03D_POLICY_VERSION = "SIG03D_REFERENCE_BACKTEST_API_V1"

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
    conflict_review_status: Literal["REVIEW_REQUIRED", "NO_PENDING_CONFLICTS", "LEGACY_LEDGER_UNAVAILABLE"]
    conflict_dates: list[date]


def conflict_blocked():
    return error(409, "REFERENCE_PRICE_CONFLICT_REVIEW_REQUIRED",
                 "분석 대상 기간에 미해결 시세 충돌이 있습니다. 충돌 검토 후 다시 조회하세요.")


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
            ledger = begin_reference_snapshot(db)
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
            review = review_selected(db, bars, ledger=ledger)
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
                "conflict_review_status": review.status,
                "conflict_dates": list(review.dates),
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
    if history["conflict_review_status"] == "REVIEW_REQUIRED":
        return conflict_blocked()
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
    if history["conflict_review_status"] == "REVIEW_REQUIRED":
        return conflict_blocked()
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


def backtest_enabled():
    """SIG03D requires MD07 history display; SIG01/SIG02 remain independent panels."""
    return enabled() and os.getenv("FOLIOSENTRY_SIG03_REFERENCE_BACKTEST_ENABLED") == "yes"


def _decimal_str(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def _strip_precompletion(codes: list[str] | tuple[str, ...], *, completed: bool) -> list[str]:
    """On completed OK, drop pre-completion markers from readiness and backtest.

    INVALID_SERIES keeps inherited FORWARD_RETURNS_* markers (SIG03C contract).
    Quality/safety blockers are never stripped here.
    """
    if not completed:
        return list(codes)
    deny = COMPLETED_CONTRADICTIONS | READINESS_PRECOMPLETION
    return [code for code in codes if code not in deny]


def _raw_partial_filters(instrument_id, latest_allowed: date):
    return (
        PriceBar.instrument_id == instrument_id,
        PriceBar.timeframe == "1d", PriceBar.price_basis == "RAW",
        PriceBar.source == "KIS", PriceBar.quality_status == "PARTIAL",
        PriceBar.is_final.is_(False), PriceBar.source_observed_at.is_(None),
        PriceBar.session_date <= latest_allowed,
    )


def _snapshot_stmt(filters):
    """One statement: matching-row total via COUNT(*) OVER() + latest ≤120 bars.

    Window aggregate runs over the filtered set before LIMIT, so
    ``stored_before_truncation`` and the selected rows share one SQL snapshot
    (MD08B2 / MD08A §7). Empty filters yield zero rows → caller maps to
    total=0, truncated=false, empty bars.
    """
    snapshot_total = func.count().over().label("snapshot_total")
    return (
        select(PriceBar, snapshot_total)
        .where(*filters)
        .order_by(PriceBar.session_date.desc())
        .limit(SIG03_MAX_INPUT_BARS)
    )


def _load_backtest_snapshot(tracked_id: UUID):
    """Load latest RAW/PARTIAL/nonfinal bars (≤120) for one tracked instrument.

    Returns (identity, latest_allowed_date, bars, truncated, total_stored_available)
    or a JSONResponse error. Read-only SELECT; never writes or calls KIS.
    """
    with Session(get_engine()) as db:
        ledger = begin_reference_snapshot(db)
        row = db.scalars(select(Instrument).join(
            TrackedInstrument, TrackedInstrument.instrument_id == Instrument.id
        ).where(TrackedInstrument.id == tracked_id,
                Instrument.active.is_(True))).one_or_none()
        if row is None:
            return error(404, "TRACKED_NOT_FOUND", "등록 종목을 찾을 수 없습니다.")
        identity = InstrumentIdentity(row.market, row.exchange_mic,
                                      row.normalized_symbol, row.currency)
        now = datetime.now(timezone.utc)
        latest_allowed = now.astimezone(identity.exchange_timezone).date() - timedelta(days=1)
        filters = _raw_partial_filters(row.id, latest_allowed)
        # Single-statement snapshot: do not split COUNT and SELECT (MD08B2).
        rows = db.execute(_snapshot_stmt(filters)).all()
        if not rows:
            review_selected(db, (), ledger=ledger)
            return identity, latest_allowed, tuple(), False, 0
        total_available = int(rows[0].snapshot_total)
        truncated = total_available > SIG03_MAX_INPUT_BARS
        # Query returns newest-first; reverse to chronological ascending.
        selected = [item[0] for item in reversed(rows)]
        if len(selected) != min(total_available, SIG03_MAX_INPUT_BARS):
            raise ValueError("SIG03D_SNAPSHOT_INCONSISTENT")
        if truncated and len(selected) != SIG03_MAX_INPUT_BARS:
            raise ValueError("SIG03D_SNAPSHOT_INCONSISTENT")
        if review_selected(db, selected, ledger=ledger).dates:
            return conflict_blocked()
        bars: list[UnverifiedPriceBar] = []
        for bar in selected:
            fetched = bar.fetched_at
            if fetched.tzinfo is None or fetched.utcoffset() is None:
                if db.bind.dialect.name != "sqlite":
                    raise ValueError("SIG03D_INVALID_RECEIPT")
                fetched = fetched.replace(tzinfo=timezone.utc)
            fetched = fetched.astimezone(timezone.utc)
            if fetched > now + timedelta(seconds=5) or bar.session_date >= fetched.astimezone(
                    identity.exchange_timezone).date():
                raise ValueError("SIG03D_INVALID_RECEIPT")
            bars.append(UnverifiedPriceBar(
                session_date=bar.session_date, price_basis="RAW",
                open=bar.open, high=bar.high, low=bar.low, close=bar.close,
                volume=int(bar.volume), fetched_at=fetched,
            ))
        return identity, latest_allowed, tuple(bars), truncated, total_available


@router.get("/market-data/backtest-capabilities")
def backtest_capabilities():
    return {"reference_backtest_enabled": backtest_enabled()}


@router.get("/tracked/{tracked_id}/reference-backtest")
def reference_backtest(
    tracked_id: UUID,
    include_evaluations: bool = Query(False),
):
    """Owner-only SIG03A readiness + SIG03C research stats from one stored snapshot.

    Uses at most 120 latest RAW/PARTIAL/nonfinal bars for the instrument.
    One SIG03C compute (single internal SIG03B replay). No KIS, writes, or
    trade/alert authorization.
    """
    if not backtest_enabled():
        return error(503, "SIG03_DISABLED", "참고 백테스트 연구가 아직 활성화되지 않았습니다.")
    try:
        loaded = _load_backtest_snapshot(tracked_id)
        if not isinstance(loaded, tuple):
            return loaded
        identity, latest_allowed, bars, truncated, total_available = loaded
        readiness = diagnose_reference_data_readiness(
            bars, identity=identity, latest_allowed_date=latest_allowed,
        )
        # Single SIG03C call: internally recomputes SIG03B once from the same bars.
        stats = compute_reference_backtest_stats(
            bars, identity=identity, latest_allowed_date=latest_allowed,
        )
        completed = stats.status == "REFERENCE_BACKTEST_STATS_OK"
        readiness_findings = _strip_precompletion(readiness.findings, completed=completed)
        readiness_blockers = _strip_precompletion(readiness.blockers, completed=completed)
        backtest_findings = _strip_precompletion(stats.findings, completed=completed)
        backtest_blockers = _strip_precompletion(stats.blockers, completed=completed)
        # SIG03A actual sample fields stay 0 by contract; research samples live in stats.
        if readiness.actual_backtest_eligible_evaluation_points != 0:
            raise BacktestStatsError("SIG03D_READINESS_ACTUAL_SAMPLES_NONZERO")
        replay_start = bars[0].session_date if bars else None
        replay_end = bars[-1].session_date if bars else None
        evaluations = None
        if include_evaluations:
            evaluations = [
                {
                    "evaluation_date": c.evaluation_date,
                    "bias_status": c.bias_status,
                    "up_score": c.up_score,
                    "down_score": c.down_score,
                }
                for c in stats.scored_cutoffs
            ]
        return {
            "tracked_id": tracked_id,
            "policy_version": SIG03D_POLICY_VERSION,
            "stats_policy_version": BACKTEST_STATS_POLICY_VERSION,
            "readiness_policy_version": READINESS_POLICY_VERSION,
            "reference_only": True,
            "analysis_eligible": False,
            "signal_eligible": False,
            "trade_signal": None,
            "alert_allowed": False,
            "retrospective_replay_only": True,
            "contemporaneous_availability_verified": False,
            "trading_day_completeness_verified": False,
            "fills_or_strategy_pnl": False,
            "dividends_fees_slippage_included": False,
            "overlapping_samples_independent": False,
            "statistical_significance_claimed": False,
            "strategy_validation_success_claimed": False,
            "coverage_verified": False,
            "finality_verified": False,
            "corporate_actions_verified": False,
            "latest_allowed_date": latest_allowed,
            "input_truncated": truncated,
            # Exact DB matching-row count vs analysis input after ≤120 truncation.
            "stored_before_truncation": total_available,
            "replay_input_rows": len(bars),
            "replay_input_start_date": replay_start,
            "replay_input_end_date": replay_end,
            "evaluation_window_start": readiness.requested_window_start,
            "evaluation_window_end": readiness.requested_window_end,
            "change_rate_unit": "FRACTION",
            "min_sample_threshold": stats.min_sample_threshold,
            "readiness": {
                "status": readiness.status,
                "total_stored_count": readiness.total_stored_count,
                "valid_observation_count": readiness.valid_observation_count,
                "out_of_window_excluded_count": readiness.out_of_window_excluded_count,
                "observation_span_start": readiness.observation_span_start,
                "observation_span_end": readiness.observation_span_end,
                "latest_session_date": readiness.latest_session_date,
                "calendar_lag_days": readiness.calendar_lag_days,
                "indicator_warmup_met": readiness.indicator_warmup_met,
                "min_observations_met": readiness.min_observations_met,
                "indicators_computable": readiness.indicators_computable,
                "theoretical_evaluation_point_upper_bound": (
                    readiness.theoretical_evaluation_point_upper_bound
                ),
                "actual_backtest_eligible_evaluation_points": (
                    readiness.actual_backtest_eligible_evaluation_points
                ),
                "findings": readiness_findings,
                "blockers": readiness_blockers,
            },
            "backtest": {
                "status": stats.status,
                "replay_status": stats.replay_status,
                "successful_scored_cutoff_count": stats.successful_scored_cutoff_count,
                "findings": backtest_findings,
                "blockers": backtest_blockers,
                "stats": [
                    {
                        "group": s.group,
                        "horizon": s.horizon,
                        "sample_count": s.sample_count,
                        "incomplete_count": s.incomplete_count,
                        "mean_return": _decimal_str(s.mean_return),
                        "median_return": _decimal_str(s.median_return),
                        "up_count": s.up_count,
                        "down_count": s.down_count,
                        "flat_count": s.flat_count,
                        "directional_hit_rate": _decimal_str(s.directional_hit_rate),
                        "sample_status": s.sample_status,
                        "low_sample": s.low_sample,
                    }
                    for s in stats.stats
                ],
            },
            "evaluations": evaluations,
        }
    except MarketDataContractError:
        return error(422, "SIG03_UNSUPPORTED_INSTRUMENT", "지원하지 않는 종목입니다.")
    except (SQLAlchemyError, ValueError, ReadinessError, BacktestStatsError,
            IndicatorError, ArithmeticError, TypeError):
        return error(503, "SIG03_UNAVAILABLE", "저장된 참고 일봉의 백테스트 연구를 계산할 수 없습니다.")
