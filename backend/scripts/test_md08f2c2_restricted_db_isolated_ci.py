"""Real PostgreSQL least-privilege + Unix relay acceptance, GitHub CI only.

Creates a separate disposable database and two roles on the dedicated CI
PostgreSQL service. No production DB, credentials or Docker inspection.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import psycopg
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app import md08_c5f2c1_db_relay as relay
from app.md08_c5f2a_unix_relay import RelayLimits
from app.md08_c5f2c2_restricted_db import (
    CANDIDATE_SQL, DEFINER_ROLE, WORKER_ROLE, _WRITE_BAR,
    persist_restricted_reference_batch,
)
from app.md08_instrument_resolve import resolve_bound_pilot_from_session
from app.md08_long_history_collector import CollectorError
from app.md08_md06_observation import count_active_tracked_targets
from app.market_data import DailyBarBatch, DailyBarCandidate
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_repository import PriceBarStorageError

DB = "folio_md08_c2_ci"
ADMIN = "folio_ci"
PASSWORD = "ci-only-not-a-real-secret"
KR = "KR:005930"
US = "US:AAPL"

# Explicitly match the existing ephemeral service contract. Do not use
# arbitrary connection strings, host overrides or a production DB name.
if not (
    os.environ.get("GITHUB_ACTIONS") == "true"
    and os.environ.get("FOLIOSENTRY_MD08F2C2_ISOLATED_DB_TEST") == "yes"
    and os.environ.get("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
    and os.environ.get("FOLIOSENTRY_DB_PORT") == "5432"
    and os.environ.get("FOLIOSENTRY_DB_NAME") == ADMIN
    and os.environ.get("FOLIOSENTRY_DB_USER") == ADMIN
    and os.environ.get("FOLIOSENTRY_DB_PASSWORD") == PASSWORD
    and not os.environ.get("FOLIOSENTRY_DB_PASSWORD_FILE")
):
    raise SystemExit("MD08_F2C2_ISOLATED_CI_GUARD_REQUIRED")


def admin_connect(db=ADMIN):
    assert db in (ADMIN, DB)
    return psycopg.connect(host="127.0.0.1", hostaddr="127.0.0.1", port=5432,
                           dbname=db, user=ADMIN, password=PASSWORD,
                           connect_timeout=2, sslmode="disable",
                           options="-c statement_timeout=10000 -c lock_timeout=2000")


def engine_for(db, role, password, host):
    assert db == DB
    return create_engine(URL.create("postgresql+psycopg", username=role,
                         password=password, host=host, port=5432, database=db),
                         poolclass=NullPool, hide_parameters=True,
                         connect_args={"connect_timeout": 2, "sslmode": "disable",
                                       "options": "-c statement_timeout=5000 -c lock_timeout=1000"})


def assert_denied(session, statement, params=None, code="42501"):
    try:
        with session.begin_nested():
            session.execute(text(statement), params or {})
    except DBAPIError as exc:
        assert exc.orig.sqlstate == code, exc.orig.sqlstate
    else:
        raise AssertionError("operation unexpectedly permitted")


def assert_candidate_denied(session, params, code):
    try:
        with session.begin_nested():
            session.execute(_WRITE_BAR, params).scalar_one()
    except DBAPIError as exc:
        assert exc.orig.sqlstate == "P0001"
        assert exc.orig.diag.message_primary == code
    else:
        raise AssertionError("restricted function accepted forbidden input")


def seed(engine):
    ids = {}
    with Session(engine) as db, db.begin():
        for market, mic, symbol, currency, zone in (
            ("KR", "XKRX", "005930", "KRW", "Asia/Seoul"),
            ("US", "XNAS", "AAPL", "USD", "America/New_York"),
            ("KR", "XKRX", "880099", "KRW", "Asia/Seoul"),
        ):
            inst = Instrument(market=market, exchange_mic=mic, symbol=symbol,
                              normalized_symbol=symbol, currency=currency,
                              name="CI synthetic instrument", asset_type="STOCK",
                              timezone=zone, active=True)
            db.add(inst)
            db.flush()
            ids[symbol] = inst.id
            db.add(TrackedInstrument(instrument_id=inst.id, kind="HOLDING",
                                     quantity=Decimal("2"), average_cost=Decimal("100"),
                                     memo="synthetic-private-memo"))
    return ids


def run_role_checks(db, admin_engine, ids):
    now = datetime.now(timezone.utc)
    day = (now - timedelta(days=3)).date()
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    new_day = day - timedelta(days=1)
    while new_day.weekday() >= 5:
        new_day -= timedelta(days=1)
    with db.begin():
        assert db.execute(text("SELECT current_user, session_user, current_database()")).one() == (
            WORKER_ROLE, WORKER_ROLE, DB,
        )
        kr = resolve_bound_pilot_from_session(db, KR)
        us = resolve_bound_pilot_from_session(db, US)
        assert kr.instrument_id == ids["005930"] and us.instrument_id == ids["AAPL"]
        try:
            resolve_bound_pilot_from_session(db, "KR:880099")
        except CollectorError as exc:
            assert str(exc) == "MD08_C3_INSTRUMENT_OUTSIDE_PILOT"
        else:
            raise AssertionError("nonpilot resolved")
        # Same connection, short independent session semantics are verified
        # below with an explicit projection; count helper tested separately.
        assert db.execute(text("""
            SELECT i.market, count(*) FROM public.instrument i
            JOIN public.tracked_instrument t ON t.instrument_id=i.id
            WHERE i.active IS TRUE GROUP BY i.market ORDER BY i.market
        """)).all() == [("KR", 2), ("US", 1)]

        for statement in (
            "SELECT quantity FROM public.tracked_instrument",
            "SELECT average_cost FROM public.tracked_instrument",
            "SELECT memo FROM public.tracked_instrument",
            "SELECT * FROM public.auth_owner",
            "SELECT * FROM public.auth_session",
            "SELECT * FROM public.price_bar",
            "SELECT id FROM public.instrument FOR UPDATE",
            "UPDATE public.instrument SET active=false WHERE false",
            "UPDATE public.price_bar SET volume=1 WHERE false",
            "DELETE FROM public.price_bar WHERE false",
            "INSERT INTO public.price_bar DEFAULT VALUES",
            "CREATE TABLE public.md08_forbidden (id int)",
            "CREATE TEMP TABLE md08_forbidden (id int)",
            "CREATE SCHEMA md08_forbidden",
            "SET ROLE folio_md08_definer",
        ):
            assert_denied(db, statement)

        bar = DailyBarCandidate(day, Decimal("100"), Decimal("110"), Decimal("90"),
                                Decimal("105"), 123, "RAW", "KIS", now)
        batch = DailyBarBatch(kr.identity, (bar,))
        first = persist_restricted_reference_batch(db, kr, batch, now=now, allow_write=True)
        assert (first.inserted, first.unchanged) == (1, 0)
        # The function lock survives function return and nested savepoint release.
        with admin_engine.connect() as other:
            other.execute(text("SET LOCAL lock_timeout = '100ms'"))
            try:
                other.execute(text("UPDATE public.instrument SET active=active WHERE id=:id"),
                              {"id": kr.instrument_id})
            except DBAPIError as exc:
                assert exc.orig.sqlstate == "55P03"
            else:
                raise AssertionError("instrument row lock not held")
            finally:
                other.rollback()

        # Fixed SQL classification, no caller-selected source/basis/finality.
        params = {"key": KR, "instrument": kr.instrument_id, "day": new_day,
                  "open": Decimal("100"), "high": Decimal("110"), "low": Decimal("90"),
                  "close": Decimal("105"), "volume": 123, "fetched": now}
        for overrides, code in (
            ({"instrument": ids["880099"]}, "MD08_F2C2_PILOT_DENIED"),
            ({"instrument": ids["AAPL"]}, "MD08_F2C2_PILOT_DENIED"),
            ({"key": "KR:880099"}, "MD08_F2C2_PILOT_DENIED"),
            ({"day": now.date() + timedelta(days=1)}, "MD08_F2C2_BAR_DENIED"),
            ({"volume": -1}, "MD08_F2C2_BAR_DENIED"),
            ({"open": Decimal("NaN")}, "MD08_F2C2_BAR_DENIED"),
            ({"fetched": now - timedelta(days=2)}, "MD08_F2C2_BAR_DENIED"),
        ):
            assert_candidate_denied(db, {**params, **overrides}, code)

    # Real committed replay preserves first fetched_at; mismatch rolls back
    # earlier insert in the same batch, even if caller commits outer transaction.
    with db.begin():
        replay = persist_restricted_reference_batch(db, kr, batch, now=now, allow_write=True)
        assert (replay.inserted, replay.unchanged) == (0, 1)
        mixed = DailyBarBatch(kr.identity, (replace(bar, session_date=new_day),
                                          replace(bar, close=Decimal("106"))))
        try:
            persist_restricted_reference_batch(db, kr, mixed, now=now, allow_write=True)
        except PriceBarStorageError as exc:
            assert str(exc) == "PRICE_BAR_CONFLICT_NEEDS_REVIEW"
        else:
            raise AssertionError("conflict accepted")

    with admin_engine.connect() as other:
        row = other.execute(text("""
            SELECT instrument_id, session_date, price_basis, source, quality_status,
                   is_final, source_observed_at, fetched_at, close
            FROM public.price_bar
        """)).one()
        assert tuple(row) == (kr.instrument_id, day, "RAW", "KIS", "PARTIAL",
                              False, None, now, Decimal("105"))
        assert other.execute(text("SELECT count(*) FROM public.tracked_instrument")).scalar_one() == 3
        assert other.execute(text("SELECT quantity FROM public.tracked_instrument LIMIT 1")).scalar_one() == 2
    print("FOLIOSENTRY_MD08F2C2_RESTRICTED_SQL_AND_REPLAY_PASS")


def relay_acceptance(admin_engine, ids, password):
    # Real libpq authentication through the standard named Unix socket and
    # the existing common TCP relay. Only the CI test substitutes the live
    # gate, pin peer expectation and dial; real production pin inspection
    # is NOT bypassed by application code.
    pin = relay.DbEndpointPin(container_id="a"*64, image_id="sha256:"+"b"*64,
                             network_id="c"*64, endpoint_id="d"*64,
                             ipv4="172.24.0.5", prefix_len=16)
    with tempfile.TemporaryDirectory(prefix="md08-pg-") as name:
        root = Path(name)
        secret = root / "worker-secret"
        fd = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(password)
        assert secret.stat().st_mode & 0o777 == 0o600
        obj = relay.PostgresFixedRelay(directory=root, pin=pin,
                                       deadline=time.monotonic()+60,
                                       limits=RelayLimits(max_connections=2, idle_seconds=10))
        errors, results, dials = [], [], []
        def local_dial(_pin, deadline):
            dials.append(1)
            raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                raw.settimeout(min(2, deadline-time.monotonic()))
                raw.connect(("127.0.0.1", 5432))
                return raw
            except BaseException:
                raw.close()
                raise
        def serve():
            try:
                for _ in range(2):
                    results.append(obj.serve_one())
            except BaseException as exc:
                errors.append(exc)
        with patch.object(relay, "_require_live_gate", lambda: None), \
                patch.object(relay, "_dial_db", local_dial), \
                patch.object(obj, "_pin", SimpleNamespace(ipv4="127.0.0.1")):
            with obj:
                worker = threading.Thread(target=serve, daemon=True)
                worker.start()
                restricted_engine = engine_for(DB, WORKER_ROLE, secret.read_text(), str(root))
                try:
                    assert count_active_tracked_targets(lambda: Session(restricted_engine)) == (2, 1)
                    with Session(restricted_engine) as session:
                        # Hold one physical connection for all checks, despite
                        # multiple transactions, so one relay connection suffices.
                        pass
                    with restricted_engine.connect() as conn:
                        with Session(bind=conn) as session:
                            run_role_checks(session, admin_engine, ids)
                finally:
                    restricted_engine.dispose()
                    worker.join(65)
                assert not worker.is_alive()
                assert not errors, errors
                assert len(results) == 2 and len(dials) == 2
                assert all(r.client_bytes > 0 and r.upstream_bytes > 0 for r in results)
            assert not obj.path.exists()
    print("FOLIOSENTRY_MD08F2C2_LIBPQ_UNIX_RELAY_PASS")


def main():
    password = secrets.token_urlsafe(32)
    created_db = False
    created_roles = []
    engine = None
    try:
        with admin_connect() as admin:
            admin.autocommit = True
            assert admin.execute("SELECT current_database(), current_user").fetchone() == (ADMIN, ADMIN)
            # Never reuse or delete a pre-existing database or role.
            assert admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", (DB,)).fetchone() is None
            for role in (WORKER_ROLE, DEFINER_ROLE):
                assert admin.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone() is None
            admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(DB)))
            created_db = True
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE "
                                  "NOREPLICATION NOBYPASSRLS PASSWORD {}").format(
                                      sql.Identifier(WORKER_ROLE), sql.Literal(password)))
            created_roles.append(WORKER_ROLE)
            admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB "
                                  "NOCREATEROLE NOREPLICATION NOBYPASSRLS").format(sql.Identifier(DEFINER_ROLE)))
            created_roles.append(DEFINER_ROLE)
        # Apply the existing Alembic schema only in the newly created fixture DB.
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True,
                       env={**os.environ, "FOLIOSENTRY_DB_NAME": DB}, timeout=60)
        with admin_connect(DB) as admin:
            assert admin.execute("SELECT current_database()").fetchone() == (DB,)
            # Fixture-only ACL tightening. Do NOT apply to existing production
            # databases or revoke other users' access by default.
            admin.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(DB)))
            admin.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(DB), sql.Identifier(WORKER_ROLE)))
            admin.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
            for statement in CANDIDATE_SQL:
                admin.execute(statement)
            facts = admin.execute("""
                SELECT rolname, rolcanlogin, rolsuper, rolinherit, rolcreaterole,
                       rolcreatedb, rolreplication, rolbypassrls FROM pg_roles
                 WHERE rolname IN (%s,%s) ORDER BY rolname
            """, (DEFINER_ROLE, WORKER_ROLE)).fetchall()
            assert facts == [(DEFINER_ROLE, False, False, False, False, False, False, False),
                             (WORKER_ROLE, True, False, False, False, False, False, False)]
            assert admin.execute("""
                SELECT count(*) FROM pg_auth_members
                 WHERE member IN (SELECT oid FROM pg_roles WHERE rolname IN (%s,%s))
            """, (DEFINER_ROLE, WORKER_ROLE)).fetchone() == (0,)
        engine = engine_for(DB, ADMIN, PASSWORD, "127.0.0.1")
        ids = seed(engine)
        relay_acceptance(engine, ids, password)
    finally:
        if engine is not None:
            engine.dispose()
        with admin_connect() as admin:
            admin.autocommit = True
            if created_db:
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(DB)))
            for role in reversed(created_roles):
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
    print("FOLIOSENTRY_MD08F2C2_ISOLATED_POSTGRES_PASS")


if __name__ == "__main__":
    main()
