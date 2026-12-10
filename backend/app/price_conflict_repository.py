"""MD06 conflict ledger and explicit resolution candidate.

CI or separately admitted release scope only. Caller owns outer commit; every operation is staged
in a savepoint. Approval/evidence identifiers are caller assertions, not
authentication or verification. Never output source values or raw exceptions.
"""
from dataclasses import dataclass
from datetime import datetime
import re
from uuid import UUID, uuid4

from sqlalchemy import select, update, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.market_data import DailyBarBatch
from app.portfolio_models import Instrument
from app.price_models import PriceBar
from app.price_quality import validate_reference_batch
from app.price_repository import (
    Md06ConflictWriteResult, PriceBarStorageError,
    _insert_validated, _require_md06_ci,
)
from app.price_conflict_models import PRICE_CONFLICT as C, PRICE_RESOLUTION as R
from app.quality_evidence_models import PriceQualityEvidence
from app import md06_release_admission as admission

FIELDS = ("open", "high", "low", "close", "volume")
FLAG = "FOLIOSENTRY_MD06_R4C2_ISOLATED_DB_TEST"
REVISION = "20261210_conflict01"


def require(session, allow_write, *, scope="collection"):
    if allow_write is not True:
        raise PriceBarStorageError("PRICE_CONFLICT_WRITE_DISABLED")
    if not isinstance(session, Session):
        raise PriceBarStorageError("PRICE_CONFLICT_INPUT_INVALID")
    if scope not in ("collection", "resolution"):
        raise PriceBarStorageError("PRICE_CONFLICT_INPUT_INVALID")
    if admission.configured(scope):
        try:
            admission.require_database(session, scope)
        except ValueError:
            raise PriceBarStorageError("MD06_RELEASE_ADMISSION_REQUIRED") from None
    else:
        _require_md06_ci(session, FLAG)
    if session.execute(text("SELECT version_num FROM alembic_version")).scalars().all() != [REVISION]:
        raise PriceBarStorageError("PRICE_CONFLICT_SCHEMA_REQUIRED")


def aware(value):
    return isinstance(value, datetime) and value.utcoffset() is not None


def reference_row(row):
    return (row is not None and row.timeframe == "1d" and row.source == "KIS"
            and row.price_basis == "RAW" and row.quality_status == "PARTIAL"
            and row.is_final is False and row.source_observed_at is None)


@dataclass(frozen=True)
class LedgerResult:
    storage: Md06ConflictWriteResult
    created_conflicts: int
    existing_conflicts: int
    conflict_ids: tuple[UUID, ...]


def store_conflict_batch(session: Session, instrument_id: UUID,
                         batch: DailyBarBatch, *, now: datetime,
                         allow_write: bool = False) -> LedgerResult:
    require(session, allow_write)
    if not isinstance(instrument_id, UUID) or not aware(now):
        raise PriceBarStorageError("PRICE_CONFLICT_INPUT_INVALID")
    bars = validate_reference_batch(batch, now=now)
    conflicts, ids = [], []
    created = 0

    def record(existing, incoming):
        nonlocal created
        if not reference_row(existing) or not aware(existing.fetched_at):
            raise PriceBarStorageError("PRICE_CONFLICT_BASELINE_INVALID")
        if not existing.fetched_at <= incoming.fetched_at <= now:
            raise PriceBarStorageError("PRICE_CONFLICT_RECEIPT_ORDER")
        pair = dict(price_bar_id=existing.id, old_fetched_at=existing.fetched_at)
        pair.update({"old_" + n: getattr(existing, n) for n in FIELDS})
        pair.update({"incoming_" + n: getattr(incoming, n) for n in FIELDS})
        identifier = session.execute(insert(C).values(
            id=uuid4(), incoming_fetched_at=incoming.fetched_at,
            detected_at=now, **pair,
        ).on_conflict_do_nothing(constraint="uq_price_conflict_pair")
          .returning(C.c.id)).scalar_one_or_none()
        if identifier is None:
            identifier = session.execute(select(C.c.id).where(
                *(C.c[k] == v for k, v in pair.items())
            )).scalar_one_or_none()
            if identifier is None:
                raise PriceBarStorageError("PRICE_CONFLICT_LEDGER_RACE")
        else:
            created += 1
        ids.append(identifier)

    # The recorder is called inside the repository's same batch savepoint.
    # If recording any conflict fails, all preceding price and ledger DML rolls back.
    result = _insert_validated(session, instrument_id, batch, bars,
                               conflicts=conflicts, record_conflict=record)
    return LedgerResult(Md06ConflictWriteResult(
        result.inserted, result.unchanged, tuple(conflicts)),
        created, len(ids) - created, tuple(ids))


def resolve_conflict(session: Session, conflict_id: UUID, *,
                     approval_id: UUID, decision: str, evidence_sha256: str,
                     now: datetime, allow_write: bool = False,
                     confirm_resolution: bool = False) -> str:
    require(session, allow_write, scope="resolution")
    if confirm_resolution is not True:
        raise PriceBarStorageError("PRICE_CONFLICT_APPROVAL_REQUIRED")
    if (not isinstance(conflict_id, UUID) or not isinstance(approval_id, UUID)
            or conflict_id.int == 0 or approval_id.int == 0
            or decision not in ("KEEP_EXISTING", "CORRECTED")
            or not isinstance(evidence_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", evidence_sha256) is None
            or evidence_sha256 == "0" * 64 or not aware(now)):
        raise PriceBarStorageError("PRICE_CONFLICT_INPUT_INVALID")
    with session.begin_nested():
        item = session.execute(select(C).where(C.c.id == conflict_id)).mappings().one_or_none()
        if item is None:
            raise PriceBarStorageError("PRICE_CONFLICT_NOT_FOUND")
        # Same lock order as candidate ingestion: instrument before price bar.
        instrument_id = session.scalar(select(PriceBar.instrument_id).where(
            PriceBar.id == item["price_bar_id"]))
        instrument = session.get(Instrument, instrument_id, populate_existing=True,
                                 with_for_update=True) if instrument_id else None
        if instrument is None or not instrument.active:
            raise PriceBarStorageError("PRICE_CONFLICT_INSTRUMENT_INVALID")
        bar = session.get(PriceBar, item["price_bar_id"], populate_existing=True,
                          with_for_update=True)
        if not reference_row(bar):
            raise PriceBarStorageError("PRICE_CONFLICT_BASELINE_INVALID")
        previous = session.execute(select(R).where(
            R.c.conflict_id == conflict_id)).mappings().one_or_none()
        if previous is not None:
            if (previous["approval_id"], previous["decision"], previous["evidence_sha256"]) == (
                    approval_id, decision, evidence_sha256):
                return "ALREADY_RESOLVED"
            raise PriceBarStorageError("PRICE_CONFLICT_ALREADY_RESOLVED")
        if now < item["detected_at"]:
            raise PriceBarStorageError("PRICE_CONFLICT_RESOLUTION_TIME")
        if (bar.fetched_at != item["old_fetched_at"]
                or any(getattr(bar, n) != item["old_" + n] for n in FIELDS)):
            raise PriceBarStorageError("PRICE_CONFLICT_STALE_BASELINE")
        if session.scalar(select(R.c.conflict_id).where(R.c.approval_id == approval_id)) is not None:
            raise PriceBarStorageError("PRICE_CONFLICT_APPROVAL_REUSED")
        if decision == "CORRECTED":
            # Resolve competing candidates explicitly before correction.
            pending_other = session.scalar(select(C.c.id).outerjoin(
                R, C.c.id == R.c.conflict_id).where(
                    C.c.price_bar_id == bar.id, C.c.id != conflict_id,
                    R.c.conflict_id.is_(None)).limit(1))
            if pending_other is not None:
                raise PriceBarStorageError("PRICE_CONFLICT_COMPETING_PENDING")
            # Existing immutable MD04 evidence could refer to the old receipt;
            # do not invalidate that evidence by changing the price bar.
            if session.scalar(select(PriceQualityEvidence.id).where(
                    PriceQualityEvidence.price_bar_id == bar.id).limit(1)) is not None:
                raise PriceBarStorageError("PRICE_CONFLICT_QUALITY_EVIDENCE_PRESENT")
            if item["incoming_fetched_at"] <= bar.fetched_at:
                raise PriceBarStorageError("PRICE_CONFLICT_RECEIPT_ORDER")
            session.execute(update(PriceBar).where(PriceBar.id == bar.id).values(
                **{n: item["incoming_" + n] for n in FIELDS},
                fetched_at=item["incoming_fetched_at"],
            ))
        # No separate commit, and no mutation of either immutable audit table.
        # A duplicate approval race aborts this savepoint including the price update.
        session.execute(insert(R).values(
            conflict_id=conflict_id, approval_id=approval_id, decision=decision,
            evidence_sha256=evidence_sha256, resolved_at=now,
        ))
    return decision
