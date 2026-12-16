"""Offline candidate guard checks; actual SQL/ACL in the isolated CI script."""
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import md08_c5f2c2_restricted_db as restricted
from app.market_data import DailyBarBatch, DailyBarCandidate
from app.md08_long_history_collector import BoundPilotInstrument, PILOT_DB_IDENTITIES
from app.md08_long_history_planner import CalendarWindow
from app.price_repository import PriceBarStorageError

NOW = datetime(2026, 12, 1, 1, tzinfo=timezone.utc)
BOUND = BoundPilotInstrument("KR:005930", uuid4(), PILOT_DB_IDENTITIES["KR:005930"])
BAR = DailyBarCandidate(date(2026, 11, 19), Decimal("100"), Decimal("110"),
                        Decimal("90"), Decimal("105"), 123, "RAW", "KIS", NOW)
BATCH = DailyBarBatch(BOUND.identity, (BAR,))
# Synthetic scope inputs: guard tests must reach the original guard rather
# than fail at Python argument binding after the F3B1 signature change.
SCOPE = {
    "approval_id": "synthetic-f3b1-unit-test",
    "job_id": str(uuid4()),
    "attempt_id": str(uuid4()),
    "window": CalendarWindow(date(2026, 9, 1), date(2026, 11, 30)),
}


def test_no_write_by_default():
    with Session() as db:
        with pytest.raises(PriceBarStorageError, match="PRICE_BAR_WRITE_DISABLED"):
            restricted.persist_restricted_reference_batch(db, BOUND, BATCH, now=NOW, **SCOPE)


@pytest.mark.parametrize("bound", [
    replace(BOUND, key="KR:880099"),
    replace(BOUND, instrument_id="not-a-uuid"),
    replace(BOUND, target_span_days=366),
    replace(BOUND, identity=PILOT_DB_IDENTITIES["US:AAPL"]),
])
def test_invalid_pilot_before_db_access(bound):
    with Session() as db:
        with pytest.raises(PriceBarStorageError, match="MD08_F2C2_PILOT_DENIED"):
            restricted.persist_restricted_reference_batch(db, bound, BATCH, now=NOW, allow_write=True, **SCOPE)


def test_sqlite_is_not_restricted_postgres():
    engine = create_engine("sqlite://")
    try:
        with Session(engine) as db:
            with pytest.raises(PriceBarStorageError, match="MD08_F2C2_POSTGRES_REQUIRED"):
                restricted.persist_restricted_reference_batch(db, BOUND, BATCH, now=NOW, allow_write=True, **SCOPE)
    finally:
        engine.dispose()


@pytest.mark.parametrize("url,ci", [
    ("postgresql+psycopg://folio@127.0.0.1/folio", True),
    ("postgresql+psycopg://folio_md08_writer@127.0.0.1/folio_md08_c2_ci", False),
    ("postgresql+psycopg://folio@127.0.0.1/folio_md08_c2_ci", True),
])
def test_live_and_non_ci_db_blocked_without_connect(url, ci, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true" if ci else "false")
    monkeypatch.setenv("FOLIOSENTRY_MD08F2C2_ISOLATED_DB_TEST", "yes")
    engine = create_engine(url)
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected DB connection")
    monkeypatch.setattr(engine, "connect", forbidden)
    try:
        with Session(engine) as db:
            with pytest.raises(PriceBarStorageError, match="MD08_F2C2_LIVE_DB_ROLE_BLOCKED"):
                restricted.persist_restricted_reference_batch(db, BOUND, BATCH, now=NOW, allow_write=True, **SCOPE)
    finally:
        engine.dispose()


@pytest.mark.parametrize("missing", tuple(SCOPE))
def test_scope_arguments_are_mandatory_before_any_db_access(missing):
    args = {key: value for key, value in SCOPE.items() if key != missing}
    with Session() as db:
        with pytest.raises(TypeError, match=missing):
            restricted.persist_restricted_reference_batch(
                db, BOUND, BATCH, now=NOW, allow_write=True, **args,
            )
