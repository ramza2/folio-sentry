"""MD06 R4C3-C: read-only conflict visibility and analysis admission.

PostgreSQL uses a transaction-wide repeatable-read snapshot for revision,
instrument, reference rows and conflict resolution state. No network or DML.
Only exact pre-ledger revisions may use the legacy reference analysis path.
"""
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.price_conflict_models import PRICE_CONFLICT as C, PRICE_RESOLUTION as R
from app.price_conflict_repository import REVISION
from app.price_models import PriceBar

LEGACY_REVISIONS = frozenset({
    "20261120_pricebar01", "20261123_quality01", "20261123_quality02",
})


@dataclass(frozen=True)
class ConflictReview:
    status: str
    dates: tuple[date, ...]

    def for_range(self, start, end):
        if self.status == "LEGACY_LEDGER_UNAVAILABLE":
            return self
        return checked(tuple(day for day in self.dates if start <= day <= end))


def checked(dates):
    return ConflictReview("REVIEW_REQUIRED" if dates else "NO_PENDING_CONFLICTS", dates)


def begin_reference_snapshot(db: Session) -> bool:
    """Must be called before any reads in a fresh Session.

    True means query ledger. False is known pre-ledger PostgreSQL only.
    SQLite path is for existing synthetic metadata fixtures, not supported
    production storage. It exercises the same SQL conflict check.
    """
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        return True
    if dialect != "postgresql":
        raise ValueError("REFERENCE_CONFLICT_SCHEMA_UNSUPPORTED")
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    revisions = db.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    if revisions == [REVISION]:
        return True
    if len(revisions) == 1 and revisions[0] in LEGACY_REVISIONS:
        # Never treat a mismatched stamp with existing ledger as legacy.
        tables = db.execute(text(
            "SELECT to_regclass('public.price_bar_conflict'), "
            "to_regclass('public.price_bar_conflict_resolution')"
        )).one()
        if tuple(tables) == (None, None):
            return False
    raise ValueError("REFERENCE_CONFLICT_SCHEMA_UNSUPPORTED")


def review_selected(db: Session, bars, *, ledger: bool) -> ConflictReview:
    """Only the actual selected RAW reference rows can affect this calculation.

    Always execute the ledger query on the new revision, including empty
    input, so absent/inaccessible tables fail closed instead of looking clean.
    No separate count/read under READ COMMITTED: caller owns snapshot.
    """
    if not ledger:
        return ConflictReview("LEGACY_LEDGER_UNAVAILABLE", ())
    ids = tuple(bar.id for bar in bars)
    dates = tuple(db.scalars(
        select(PriceBar.session_date).join(C, C.c.price_bar_id == PriceBar.id)
        .outerjoin(R, R.c.conflict_id == C.c.id)
        .where(PriceBar.id.in_(ids), R.c.conflict_id.is_(None))
        .distinct().order_by(PriceBar.session_date)
    ).all())
    return checked(dates)
