"""Owner-only conflict review API. Live mutations require release admission.

Read-only owner views of unverified reference history. Preview approvals are
bounded, process-local, session-bound, short-lived and single-consumption.
Only explicitly guarded PostgreSQL CI can exercise the resolution endpoint.
No KIS, arbitrary price input, external evidence verification or live activation.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from hashlib import sha256
import hmac
import json
import os
from threading import Lock
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import auth
from app import md06_release_admission as admission
from app.auth_models import AuthSession, Owner
from app.database import get_engine
from app.portfolio_api import error
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_models import PriceBar
from app.price_conflict_models import PRICE_CONFLICT as C, PRICE_RESOLUTION as R
from app.price_conflict_repository import (
    FIELDS, REVISION, require as require_ci, resolve_conflict,
)
from app.price_repository import PriceBarStorageError

READ_FLAG = "FOLIOSENTRY_MD06_CONFLICT_REVIEW_ENABLED"
CI_FLAG = "FOLIOSENTRY_MD06_R4C3B_ISOLATED_API_TEST"
TTL_SECONDS = 300
MAX_APPROVALS = 64
State = Literal["PENDING", "KEEP_EXISTING", "CORRECTED"]
Decision = Literal["KEEP_EXISTING", "CORRECTED"]


class ReviewError(ValueError):
    pass


def denied(code, status=409):
    return error(status, code, "충돌 검토 요청을 처리할 수 없습니다.")


class PrivateReviewRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request):
            try:
                return await original(request)
            except RequestValidationError:
                # Never reflect arbitrary request fields, evidence or approval ID.
                return denied("MD06_REVIEW_INPUT_INVALID", 422)

        return handler


router = APIRouter(prefix="/api/v1/market-data", route_class=PrivateReviewRoute)


class PreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Decision
    snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_text: str = Field(min_length=1, max_length=2048)
    confirm_review: StrictBool


class ExecuteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: UUID
    confirm_resolution: StrictBool


@dataclass(frozen=True)
class Approval:
    conflict_id: UUID
    session_hash: str
    decision: str
    snapshot_sha256: str
    evidence_sha256: str
    expires: float


_approvals: dict[UUID, Approval] = {}
_lock = Lock()


def _now():
    return datetime.now(timezone.utc)


def enabled():
    return os.getenv(READ_FLAG) == "yes"


def _ci_requested():
    return os.getenv(CI_FLAG) == "yes" and os.getenv("GITHUB_ACTIONS") == "true"


def _read_guard(db):
    if db.get_bind().dialect.name != "postgresql":
        raise ReviewError("MD06_REVIEW_SCHEMA_REQUIRED")
    if db.execute(text("SELECT version_num FROM alembic_version")).scalars().all() != [REVISION]:
        raise ReviewError("MD06_REVIEW_SCHEMA_REQUIRED")


def _resolution_requested():
    return _ci_requested() or admission.configured("resolution")


def _write_guard(db):
    if not _resolution_requested():
        raise ReviewError("MD06_REVIEW_LIVE_ACTIVATION_REQUIRED")
    require_ci(db, True, scope="resolution")


def _identity(request, db, *, lock=False):
    identity = getattr(request.state, "auth_identity", None)
    if not isinstance(identity, auth.AuthIdentity):
        raise ReviewError("MD06_REVIEW_AUTH_REQUIRED")
    # Revalidate session inside operation transaction, not just middleware.
    stmt = select(AuthSession).where(AuthSession.id_hash == identity.session_hash)
    if lock:
        stmt = stmt.with_for_update()
    row = db.scalars(stmt).one_or_none()
    now = auth._now()
    if (row is None or row.owner_id != 1 or row.expires_at <= now
            or now - row.last_seen_at > auth.IDLE_SECONDS
            or not hmac.compare_digest(row.csrf_token, identity.csrf_token)):
        raise ReviewError("MD06_REVIEW_AUTH_REQUIRED")
    owner = db.get(Owner, 1)
    if owner is None or owner.username != identity.username:
        raise ReviewError("MD06_REVIEW_AUTH_REQUIRED")
    return identity.session_hash


def _query():
    state = func.coalesce(R.c.decision, "PENDING").label("review_state")
    source = C.join(PriceBar, C.c.price_bar_id == PriceBar.id).join(
        Instrument, PriceBar.instrument_id == Instrument.id).outerjoin(
        TrackedInstrument, TrackedInstrument.instrument_id == Instrument.id).outerjoin(
        R, R.c.conflict_id == C.c.id)
    return select(
        *C.c, state, R.c.approval_id, R.c.evidence_sha256, R.c.resolved_at,
        PriceBar.instrument_id, PriceBar.session_date, PriceBar.fetched_at.label("current_fetched_at"),
        PriceBar.timeframe, PriceBar.source, PriceBar.price_basis, PriceBar.quality_status,
        PriceBar.is_final, PriceBar.source_observed_at,
        *[getattr(PriceBar, n).label("current_" + n) for n in FIELDS],
        Instrument.market, Instrument.normalized_symbol.label("symbol"),
        Instrument.currency, Instrument.active, TrackedInstrument.id.label("tracked_id"),
    ).select_from(source)


def _iso(value):
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _view(row):
    snapshots = {
        p: {n: format(row[p + "_" + n], "f") for n in FIELDS}
        for p in ("old", "incoming", "current")
    }
    current_matches = (snapshots["old"] == snapshots["current"]
                       and row["old_fetched_at"] == row["current_fetched_at"])
    reference_ok = (row["timeframe"] == "1d" and row["source"] == "KIS"
                    and row["price_basis"] == "RAW" and row["quality_status"] == "PARTIAL"
                    and row["is_final"] is False and row["source_observed_at"] is None)
    payload = {
        "conflict_id": str(row["id"]), "price_bar_id": str(row["price_bar_id"]),
        "instrument_id": str(row["instrument_id"]),
        "tracked_id": str(row["tracked_id"]) if row["tracked_id"] else None,
        "market": row["market"], "symbol": row["symbol"], "currency": row["currency"],
        "session_date": row["session_date"].isoformat(), "state": row["review_state"],
        "active": row["active"],
        "old": snapshots["old"], "incoming": snapshots["incoming"],
        "current": snapshots["current"],
        "old_fetched_at": _iso(row["old_fetched_at"]),
        "incoming_fetched_at": _iso(row["incoming_fetched_at"]),
        "current_fetched_at": _iso(row["current_fetched_at"]),
        "detected_at": _iso(row["detected_at"]),
        "different_fields": [n.upper() for n in FIELDS
                             if snapshots["old"][n] != snapshots["incoming"][n]],
        "baseline_matches": current_matches,
        "review_candidate": bool(row["review_state"] == "PENDING" and current_matches
                                 and reference_ok and row["active"] and row["tracked_id"]),
        "resolution": (None if row["review_state"] == "PENDING" else {
            "approval_id": str(row["approval_id"]), "decision": row["review_state"],
            "evidence_sha256": row["evidence_sha256"], "resolved_at": _iso(row["resolved_at"]),
        }),
        "reference_only": True, "quality_status": "PARTIAL", "is_final": False,
        "trade_signal": None, "alert_allowed": False,
    }
    if not reference_ok:
        raise ReviewError("MD06_REVIEW_REFERENCE_INVALID")
    payload["snapshot_sha256"] = sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")).hexdigest()
    return payload


def _detail(db, conflict_id):
    row = db.execute(_query().where(C.c.id == conflict_id)).mappings().one_or_none()
    if row is None:
        raise ReviewError("MD06_REVIEW_NOT_FOUND")
    return _view(row)


def _failure(exc):
    if isinstance(exc, ReviewError):
        code = exc.args[0]
        status = {"MD06_REVIEW_NOT_FOUND": 404, "MD06_REVIEW_AUTH_REQUIRED": 401,
                  "MD06_REVIEW_SCHEMA_REQUIRED": 503,
                  "MD06_REVIEW_LIVE_ACTIVATION_REQUIRED": 503,
                  "MD06_REVIEW_INPUT_INVALID": 422,
                  "MD06_REVIEW_APPROVAL_CAPACITY": 429}.get(code, 409)
        return denied(code, status)
    if isinstance(exc, PriceBarStorageError):
        # Repository errors are mapped, never echo arbitrary exception text.
        return denied("MD06_REVIEW_RESOLUTION_REJECTED")
    return denied("MD06_REVIEW_DB_UNAVAILABLE", 503)


def _filters(stmt, instrument_id, session_date, state=None):
    if instrument_id is not None:
        stmt = stmt.where(PriceBar.instrument_id == instrument_id)
    if session_date is not None:
        stmt = stmt.where(PriceBar.session_date == session_date)
    if state is not None:
        stmt = stmt.where(func.coalesce(R.c.decision, "PENDING") == state)
    return stmt


@router.get("/conflict-capabilities")
def capabilities():
    allowed = False
    if enabled() and admission.configured("resolution"):
        try:
            with Session(get_engine()) as db:
                admission.require_database(db, "resolution")
                allowed = True
        except (ValueError, SQLAlchemyError):
            pass
    return {"conflict_review_enabled": enabled(), "resolution_allowed": allowed,
            "live_resolution_activated": allowed,
            "approval_ttl_seconds": TTL_SECONDS, "reference_only": True}


@router.get("/conflicts")
def conflicts(request: Request, instrument_id: UUID | None = None,
              session_date: date | None = None, state: State | None = None,
              limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0, le=10000)):
    if not enabled():
        return denied("MD06_REVIEW_DISABLED", 503)
    try:
        with Session(get_engine()) as db:
            _read_guard(db)
            _identity(request, db)
            rows = db.execute(_filters(_query(), instrument_id, session_date, state)
                .order_by(C.c.detected_at.desc(), C.c.id.desc())
                .offset(offset).limit(limit + 1)).mappings().all()
            return {"items": [_view(row) for row in rows[:limit]],
                    "limit": limit, "offset": offset, "has_more": len(rows) > limit,
                    "reference_only": True}
    except (ReviewError, SQLAlchemyError) as exc:
        return _failure(exc)


@router.get("/conflicts/summary")
def summary(request: Request, instrument_id: UUID | None = None,
            session_date: date | None = None):
    if not enabled():
        return denied("MD06_REVIEW_DISABLED", 503)
    try:
        with Session(get_engine()) as db:
            _read_guard(db)
            _identity(request, db)
            state = func.coalesce(R.c.decision, "PENDING")
            stmt = select(state, func.count()).select_from(
                C.join(PriceBar, C.c.price_bar_id == PriceBar.id).outerjoin(
                    R, R.c.conflict_id == C.c.id)).group_by(state)
            counts = {"PENDING": 0, "KEEP_EXISTING": 0, "CORRECTED": 0}
            for key, count in db.execute(_filters(stmt, instrument_id, session_date)):
                if key not in counts:
                    raise ReviewError("MD06_REVIEW_STATE_INVALID")
                counts[key] = count
            return {"counts": counts, "total": sum(counts.values()), "reference_only": True}
    except (ReviewError, SQLAlchemyError) as exc:
        return _failure(exc)


@router.get("/conflicts/{conflict_id}")
def detail(conflict_id: UUID, request: Request):
    if not enabled():
        return denied("MD06_REVIEW_DISABLED", 503)
    try:
        with Session(get_engine()) as db:
            _read_guard(db)
            _identity(request, db)
            return _detail(db, conflict_id)
    except (ReviewError, SQLAlchemyError) as exc:
        return _failure(exc)


def _prune(now):
    for key in tuple(_approvals):
        if _approvals[key].expires <= now:
            del _approvals[key]


def _issue(conflict_id, session_hash, payload, snapshot):
    if not payload.confirm_review or not payload.evidence_text.strip():
        raise ReviewError("MD06_REVIEW_CONFIRM_REQUIRED")
    if not snapshot["review_candidate"] or not hmac.compare_digest(
            snapshot["snapshot_sha256"], payload.snapshot_sha256):
        raise ReviewError("MD06_REVIEW_SNAPSHOT_STALE")
    # Server hashes exact submitted UTF-8 review evidence; not proof of price
    # accuracy. Raw evidence is not retained or reflected by this service.
    try:
        digest = sha256(payload.evidence_text.encode("utf-8")).hexdigest()
    except UnicodeError:
        raise ReviewError("MD06_REVIEW_INPUT_INVALID") from None
    with _lock:
        now = monotonic()
        _prune(now)
        if len(_approvals) >= MAX_APPROVALS:
            raise ReviewError("MD06_REVIEW_APPROVAL_CAPACITY")
        aid = uuid4()
        _approvals[aid] = Approval(conflict_id, session_hash, payload.decision,
                                   snapshot["snapshot_sha256"], digest, now + TTL_SECONDS)
    return {"approval_id": str(aid), "conflict_id": str(conflict_id),
            "decision": payload.decision, "snapshot_sha256": snapshot["snapshot_sha256"],
            "evidence_sha256": digest, "expires_in_seconds": TTL_SECONDS,
            "reference_only": True}


def _consume(aid, conflict_id, session_hash):
    with _lock:
        _prune(monotonic())
        item = _approvals.get(aid)
        if (item is None or item.conflict_id != conflict_id
                or not hmac.compare_digest(item.session_hash, session_hash)):
            raise ReviewError("MD06_REVIEW_APPROVAL_INVALID")
        # Consume before mutation. Failed/uncertain commit requires fresh review,
        # never auto-retry. DB uniqueness also protects committed approval IDs.
        del _approvals[aid]
        return item


@router.post("/conflicts/{conflict_id}/approval")
def preview(conflict_id: UUID, payload: PreviewInput, request: Request):
    if not enabled():
        return denied("MD06_REVIEW_DISABLED", 503)
    if not _resolution_requested():
        return denied("MD06_REVIEW_LIVE_ACTIVATION_REQUIRED", 503)
    try:
        with Session(get_engine()) as db:
            _write_guard(db)
            session_hash = _identity(request, db)
            return _issue(conflict_id, session_hash, payload, _detail(db, conflict_id))
    except (ReviewError, PriceBarStorageError, SQLAlchemyError) as exc:
        return _failure(exc)


@router.post("/conflicts/{conflict_id}/resolve")
def execute(conflict_id: UUID, payload: ExecuteInput, request: Request):
    if not enabled():
        return denied("MD06_REVIEW_DISABLED", 503)
    if not _resolution_requested():
        return denied("MD06_REVIEW_LIVE_ACTIVATION_REQUIRED", 503)
    if not payload.confirm_resolution:
        return denied("MD06_REVIEW_CONFIRM_REQUIRED")
    try:
        with Session(get_engine()) as db, db.begin():
            _write_guard(db)
            session_hash = _identity(request, db, lock=True)
            approval = _consume(payload.approval_id, conflict_id, session_hash)
            snapshot = _detail(db, conflict_id)
            # Use collector lock order: tracked -> instrument -> price row.
            tracked = db.scalars(select(TrackedInstrument).where(
                TrackedInstrument.instrument_id == UUID(snapshot["instrument_id"])
            ).with_for_update()).one_or_none()
            if tracked is None:
                raise ReviewError("MD06_REVIEW_SNAPSHOT_STALE")
            db.get(Instrument, tracked.instrument_id, populate_existing=True, with_for_update=True)
            db.get(PriceBar, UUID(snapshot["price_bar_id"]),
                   populate_existing=True, with_for_update=True)
            # Waiting for row locks does not extend approval or session lifetime.
            if monotonic() >= approval.expires:
                raise ReviewError("MD06_REVIEW_APPROVAL_INVALID")
            _identity(request, db, lock=True)
            snapshot = _detail(db, conflict_id)
            if (not snapshot["review_candidate"] or not hmac.compare_digest(
                    approval.snapshot_sha256, snapshot["snapshot_sha256"])):
                raise ReviewError("MD06_REVIEW_SNAPSHOT_STALE")
            decision = resolve_conflict(
                db, conflict_id, approval_id=payload.approval_id,
                decision=approval.decision, evidence_sha256=approval.evidence_sha256,
                now=_now(), allow_write=True, confirm_resolution=True)
        return {"conflict_id": str(conflict_id), "state": decision,
                "approval_id": str(payload.approval_id),
                "evidence_sha256": approval.evidence_sha256, "reference_only": True,
                "trade_signal": None, "alert_allowed": False}
    except (ReviewError, PriceBarStorageError, SQLAlchemyError) as exc:
        return _failure(exc)
