"""MD-03 explicit, transaction-owned and idempotent storage for PARTIAL KIS bars.

Not imported from API, background tasks, or KIS reader. Caller supplies an
already-open SQLAlchemy Session and explicitly opts in. This helper never
opens a connection, commits a transaction, fetches prices, or marks final.
"""
from dataclasses import dataclass
from datetime import date, datetime
import os
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.market_data import DailyBarBatch
from app.portfolio_models import Instrument
from app.price_models import PriceBar
from app.price_quality import UnverifiedPriceBar, validate_batch, validate_reference_batch


class PriceBarStorageError(ValueError):
    """Fail closed, never output source data or private holdings."""


@dataclass(frozen=True)
class PriceBarWriteResult:
    inserted: int
    unchanged: int


@dataclass(frozen=True)
class Md06PriceConflict:
    session_date: date
    different_fields: tuple[str, ...]


@dataclass(frozen=True)
class Md06ConflictWriteResult:
    inserted: int
    unchanged: int
    conflicts: tuple[Md06PriceConflict, ...]

    @property
    def status(self) -> str:
        return "COMPLETE_WITH_CONFLICTS" if self.conflicts else "COMPLETE"


def _same_values(persisted: PriceBar, incoming: UnverifiedPriceBar) -> bool:
    return (
        persisted.open == incoming.open
        and persisted.high == incoming.high
        and persisted.low == incoming.low
        and persisted.close == incoming.close
        and persisted.volume == incoming.volume
        and persisted.quality_status == "PARTIAL"
        and persisted.is_final is False
        and persisted.source_observed_at is None
    )


def insert_unverified_daily_batch(
    session: Session, instrument_id: UUID, batch: DailyBarBatch, *,
    now: datetime, allow_write: bool = False,
) -> PriceBarWriteResult:
    """Only approved callers use an isolated transaction and set allow_write.

    Same source/session/basis/value repeats are NOOP (first fetched_at retained).
    Changed OHLCV for the same key is rejected, never silently overwritten.
    """
    if not allow_write:
        raise PriceBarStorageError("PRICE_BAR_WRITE_DISABLED")
    if not isinstance(session, Session) or not isinstance(instrument_id, UUID):
        raise PriceBarStorageError("PRICE_BAR_STORAGE_INPUT_INVALID")
    bars = validate_batch(batch, now=now)  # all-or-nothing validation before DML
    return _insert_validated(session, instrument_id, batch, bars)


def insert_reference_daily_batch(
    session: Session, instrument_id: UUID, batch: DailyBarBatch, *,
    now: datetime, allow_write: bool = False,
) -> PriceBarWriteResult:
    """Explicit MD06 reference-only RAW history; not calendar/finality evidence."""
    if not allow_write:
        raise PriceBarStorageError("PRICE_BAR_WRITE_DISABLED")
    if not isinstance(session, Session) or not isinstance(instrument_id, UUID):
        raise PriceBarStorageError("PRICE_BAR_STORAGE_INPUT_INVALID")
    bars = validate_reference_batch(batch, now=now)
    return _insert_validated(session, instrument_id, batch, bars)


def insert_md06_conflict_candidate(
    session: Session, instrument_id: UUID, batch: DailyBarBatch, *,
    now: datetime, allow_write: bool = False,
) -> Md06ConflictWriteResult:
    """R4C1 isolated PostgreSQL candidate ONLY, never a production entrypoint.

    Return conflict metadata in memory, not an audit record. No UPDATE/DELETE,
    no commit. Durable conflict records and analysis gating are prerequisites
    for any future runtime integration. The existing MD03/MD06/MD08 paths
    remain strict.
    """
    if allow_write is not True:
        raise PriceBarStorageError("PRICE_BAR_WRITE_DISABLED")
    if not isinstance(session, Session) or not isinstance(instrument_id, UUID):
        raise PriceBarStorageError("PRICE_BAR_STORAGE_INPUT_INVALID")
    _require_md06_ci(session, "FOLIOSENTRY_MD06_R4C1_ISOLATED_DB_TEST")
    bars = validate_reference_batch(batch, now=now)
    conflicts: list[Md06PriceConflict] = []
    result = _insert_validated(session, instrument_id, batch, bars,
                               conflicts=conflicts)
    return Md06ConflictWriteResult(
        result.inserted, result.unchanged, tuple(conflicts)
    )


def _require_md06_ci(session: Session, flag: str) -> None:
    if (
        os.getenv(flag) != "yes"
        or os.getenv("FOLIOSENTRY_DB_HOST") != "127.0.0.1"
        or os.getenv("FOLIOSENTRY_DB_NAME") != "folio_ci"
        or os.getenv("FOLIOSENTRY_DB_USER") != "folio_ci"
    ):
        raise PriceBarStorageError("MD06_R4C1_ISOLATED_ONLY")
    bind = session.get_bind()
    url = getattr(bind, "url", None)
    if url is None:
        url = bind.engine.url
    if (url.get_backend_name(), url.host, url.database, url.username) != (
        "postgresql", "127.0.0.1", "folio_ci", "folio_ci"
    ):
        raise PriceBarStorageError("MD06_R4C1_ISOLATED_ONLY")
    if tuple(session.execute(text(
        "SELECT current_database(), current_user, session_user"
    )).one()) != ("folio_ci", "folio_ci", "folio_ci"):
        raise PriceBarStorageError("MD06_R4C1_ISOLATED_ONLY")


def _insert_validated(
    session: Session, instrument_id: UUID, batch: DailyBarBatch,
    bars: tuple[UnverifiedPriceBar, ...], *,
    conflicts: list[Md06PriceConflict] | None = None,
    record_conflict=None,
) -> PriceBarWriteResult:
    if not bars:
        return PriceBarWriteResult(inserted=0, unchanged=0)

    identity = batch.instrument
    instrument = (session.get(Instrument, instrument_id) if conflicts is None
                  else session.get(Instrument, instrument_id,
                                   populate_existing=True, with_for_update=True))
    if instrument is None:
        raise PriceBarStorageError("PRICE_BAR_INSTRUMENT_NOT_FOUND")
    if (
        instrument.market != identity.market
        or instrument.exchange_mic != identity.exchange_mic
        or instrument.normalized_symbol != identity.symbol
        or instrument.currency != identity.currency
        or not instrument.active
    ):
        raise PriceBarStorageError("PRICE_BAR_INSTRUMENT_IDENTITY_MISMATCH")

    added = 0
    unchanged = 0
    # Enforce batch atomicity even if a caller catches a later conflict and
    # commits its OUTER transaction. SQLAlchemy savepoint rollback removes all
    # preceding inserts within this batch; other caller DML remains untouched.
    with session.begin_nested():
        for bar in bars:
            key = (
                PriceBar.instrument_id == instrument_id,
                PriceBar.timeframe == "1d",
                PriceBar.session_date == bar.session_date,
                PriceBar.price_basis == bar.price_basis,
                PriceBar.source == "KIS",
            )
            statement = insert(PriceBar).values(
                instrument_id=instrument_id,
                timeframe="1d", session_date=bar.session_date,
                price_basis=bar.price_basis,
                open=bar.open, high=bar.high, low=bar.low, close=bar.close,
                volume=bar.volume, source="KIS",
                source_observed_at=None, fetched_at=bar.fetched_at,
                is_final=False, quality_status="PARTIAL",
            ).on_conflict_do_nothing(
                constraint="uq_price_bar_identity_session_source",
            ).returning(PriceBar.id)
            new_id = session.execute(statement).scalar_one_or_none()
            if new_id is not None:
                added += 1
            else:
                query = select(PriceBar).where(*key)
                if conflicts is not None:
                    query = query.with_for_update().execution_options(populate_existing=True)
                existing = session.scalars(query).one_or_none()
                if existing is None:
                    raise PriceBarStorageError("PRICE_BAR_CONFLICT_NEEDS_REVIEW")
                if _same_values(existing, bar):
                    unchanged += 1
                    continue
                # Only OHLCV discrepancies on an otherwise valid existing
                # reference row are isolatable. Identity/metadata anomalies
                # and all other failures still roll back the entire batch.
                if (conflicts is None or existing.quality_status != "PARTIAL"
                        or existing.is_final is not False
                        or existing.source_observed_at is not None):
                    raise PriceBarStorageError("PRICE_BAR_CONFLICT_NEEDS_REVIEW")
                fields = tuple(name.upper() for name in (
                    "open", "high", "low", "close", "volume"
                ) if getattr(existing, name) != getattr(bar, name))
                if not fields:
                    raise PriceBarStorageError("PRICE_BAR_CONFLICT_NEEDS_REVIEW")
                if record_conflict is not None:
                    record_conflict(existing, bar)
                conflicts.append(Md06PriceConflict(bar.session_date, fields))
    # The caller owns commit/rollback; no side effects outside its transaction.
    return PriceBarWriteResult(inserted=added, unchanged=unchanged)
