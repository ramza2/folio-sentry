"""MD08C3: resolve active tracked pilot instruments from DB (session_factory).

Only 005930/XKRX/KRW and AAPL/XNAS/USD. Ops path must use this resolver with a
real Session factory — FakeStore / arbitrary resolvers are forbidden there.
"""
from __future__ import annotations

from typing import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.md08_long_history_collector import (
    PILOT_DB_IDENTITIES,
    BoundPilotInstrument,
    CollectorError,
    bind_pilot_instrument,
)
from app.md08_progress_store import instrument_key
from app.portfolio_models import Instrument, TrackedInstrument

POLICY_VERSION = "MD08C3_INSTRUMENT_RESOLVE_V1"
SessionFactory = Callable[[], Session]


def resolve_bound_pilot_from_session(session: Session, key: str) -> BoundPilotInstrument:
    """SELECT active instrument + tracked row for a fixed pilot key."""
    expected = PILOT_DB_IDENTITIES.get(key)
    if expected is None:
        raise CollectorError("MD08_C3_INSTRUMENT_OUTSIDE_PILOT")
    stmt = (
        select(
            Instrument.id, Instrument.market, Instrument.exchange_mic,
            Instrument.normalized_symbol, Instrument.currency, Instrument.active,
        )
        .join(TrackedInstrument, TrackedInstrument.instrument_id == Instrument.id)
        .where(
            Instrument.market == expected.market,
            Instrument.exchange_mic == expected.exchange_mic,
            Instrument.normalized_symbol == expected.symbol,
            Instrument.currency == expected.currency,
            Instrument.active.is_(True),
        )
    )
    row = session.execute(stmt).one_or_none()
    if row is None:
        raise CollectorError("MD08_C3_INSTRUMENT_NOT_TRACKED")
    instrument = row
    if not isinstance(instrument.id, UUID):
        raise CollectorError("MD08_C2_INSTRUMENT_ID_INVALID")
    return bind_pilot_instrument(
        key=key,
        instrument_id=instrument.id,
        market=instrument.market,
        exchange_mic=instrument.exchange_mic,
        symbol=instrument.normalized_symbol,
        currency=instrument.currency,
        active=bool(instrument.active),
    )


def make_session_factory_resolver(session_factory: SessionFactory) -> Callable[[str], BoundPilotInstrument]:
    """Ops-safe resolver: opens a short-lived Session per key lookup."""

    if not callable(session_factory):
        raise CollectorError("MD08_C3_SESSION_FACTORY_REQUIRED")

    def resolve(key: str) -> BoundPilotInstrument:
        if key not in PILOT_DB_IDENTITIES:
            raise CollectorError("MD08_C3_INSTRUMENT_OUTSIDE_PILOT")
        session = session_factory()
        try:
            return resolve_bound_pilot_from_session(session, key)
        finally:
            session.close()

    # Marker so ops runtime can reject non-DB resolvers.
    resolve.md08c3_db_resolver = True  # type: ignore[attr-defined]
    resolve.md08c3_session_factory = session_factory  # type: ignore[attr-defined]
    return resolve


def assert_ops_resolver(resolver: object) -> None:
    """Block FakeStore / arbitrary lambda resolvers on the ops CLI path."""
    if not callable(resolver):
        raise CollectorError("MD08_C3_RESOLVER_INVALID")
    if not getattr(resolver, "md08c3_db_resolver", False):
        raise CollectorError("MD08_C3_OPS_RESOLVER_REQUIRED")
    factory = getattr(resolver, "md08c3_session_factory", None)
    if not callable(factory):
        raise CollectorError("MD08_C3_SESSION_FACTORY_REQUIRED")


def assert_pilot_keys_only(keys: tuple[str, ...]) -> None:
    expected = tuple(sorted(PILOT_DB_IDENTITIES.keys()))
    if tuple(sorted(keys)) != expected:
        raise CollectorError("MD08_C3_PILOT_KEYS_MISMATCH")
    for key in keys:
        if key not in (
            instrument_key("KR", "005930"),
            instrument_key("US", "AAPL"),
        ):
            raise CollectorError("MD08_C3_INSTRUMENT_OUTSIDE_PILOT")


__all__ = (
    "POLICY_VERSION",
    "assert_ops_resolver",
    "assert_pilot_keys_only",
    "make_session_factory_resolver",
    "resolve_bound_pilot_from_session",
)
