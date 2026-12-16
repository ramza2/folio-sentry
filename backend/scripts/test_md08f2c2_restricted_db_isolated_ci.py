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
from uuid import uuid4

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
    persist_restricted_reference_batch, require_approved_window,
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


def install_fixture_scope(admin_engine, *, approval, job, attempt, key, instrument,
                          target_end, window, expired=False):
    # This admin operation is CI fixture only; no application/runtime scope
    # provisioning path is introduced. The worker never receives admin creds.
    with admin_engine.begin() as admin:
        admin.execute(text("DELETE FROM md08_restricted.approved_window"))
        admin.execute(text("""
            INSERT INTO md08_restricted.approved_window (
                singleton, approval_id, job_id, attempt_id, instrument_key,
                instrument_id, target_start, target_end, window_start, window_end, expires_at)
            VALUES (true, :approval, :job, :attempt, :key, :instrument,
                    :target_start, :target_end, :start, :end,
                    clock_timestamp() + CAST(:ttl AS integer) * interval '1 second')
        """), {"approval": approval, "job": job, "attempt": attempt, "key": key,
                "instrument": instrument, "target_start": target_end-timedelta(days=364),
                "target_end": target_end, "start": window.start, "end": window.end,
                "ttl": -1 if expired else 119})


def run_role_checks(db, admin_engine, ids):
    now = datetime.now(timezone.utc)
    day = (now - timedelta(days=10)).date()
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    new_day = day - timedelta(days=1)
    while new_day.weekday() >= 5:
        new_day -= timedelta(days=1)
    from app.md08_long_history_planner import CalendarWindow
    scope = dict(approval="synthetic-d4-role-test", job=uuid4(), attempt=uuid4(),
                 key=KR, instrument=ids["005930"], target_end=day,
                 window=CalendarWindow(day-timedelta(days=99), day))
    install_fixture_scope(admin_engine, **scope)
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
            "SELECT * FROM public.price_bar_conflict",
            "SELECT * FROM public.price_bar_conflict_resolution",
            "INSERT INTO public.price_bar_conflict DEFAULT VALUES",
            "INSERT INTO public.price_bar_conflict_resolution DEFAULT VALUES",
            "UPDATE public.price_bar_conflict SET old_close=0 WHERE false",
            "DELETE FROM public.price_bar_conflict_resolution WHERE false",
            "TRUNCATE public.price_bar",
            "TRUNCATE public.price_bar_conflict",
            "TRUNCATE public.price_bar_conflict_resolution",
            "SELECT id FROM public.instrument FOR UPDATE",
            "UPDATE public.instrument SET active=false WHERE false",
            "UPDATE public.price_bar SET volume=1 WHERE false",
            "DELETE FROM public.price_bar WHERE false",
            "INSERT INTO public.price_bar DEFAULT VALUES",
            "CREATE TABLE public.md08_forbidden (id int)",
            "CREATE TEMP TABLE md08_forbidden (id int)",
            "CREATE SCHEMA md08_forbidden",
            "SET ROLE folio_md08_definer",
            "SELECT * FROM md08_restricted.approved_window",
            "UPDATE md08_restricted.approved_window SET expires_at=clock_timestamp()",
            "DELETE FROM md08_restricted.approved_window",
            "INSERT INTO md08_restricted.approved_window DEFAULT VALUES",
        ):
            assert_denied(db, statement)

        # The old unbound function signature must not exist, even as an overload.
        assert_denied(db, """SELECT md08_restricted.write_bar(
            NULL::text, NULL::uuid, NULL::date, NULL::numeric, NULL::numeric,
            NULL::numeric, NULL::numeric, NULL::numeric, NULL::timestamptz)""", code="42883")

        bar = DailyBarCandidate(day, Decimal("100"), Decimal("110"), Decimal("90"),
                                Decimal("105"), 123, "RAW", "KIS", now)
        batch = DailyBarBatch(kr.identity, (bar,))
        verdict = dict(approval_id=scope["approval"], job_id=str(scope["job"]),
                       attempt_id=str(scope["attempt"]), bound=kr, window=scope["window"])
        require_approved_window(db, **verdict)
        scope_args = {k: v for k, v in verdict.items() if k != "bound"}
        for changes in (
            {"approval_id": "wrong"},
            {"job_id": str(uuid4())},
            {"attempt_id": str(uuid4())},
            {"bound": us},
            {"window": CalendarWindow(scope["window"].start+timedelta(days=1), day)},
        ):
            try:
                require_approved_window(db, **{**verdict, **changes})
            except PriceBarStorageError as exc:
                assert str(exc) == "MD08_F2D4_WINDOW_DENIED"
            else:
                raise AssertionError("wrong scope accepted")
        first = persist_restricted_reference_batch(db, kr, batch, now=now, allow_write=True, **scope_args)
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

        # Owner cannot replace an in-flight scope until the transaction ends.
        with admin_engine.connect() as other:
            other.execute(text("SET LOCAL lock_timeout = '100ms'"))
            try:
                other.execute(text("UPDATE md08_restricted.approved_window SET expires_at=expires_at"))
            except DBAPIError as exc:
                assert exc.orig.sqlstate == "55P03"
            else:
                raise AssertionError("approved window row lock not held")
            finally:
                other.rollback()

        # Fixed SQL classification, no caller-selected source/basis/finality.
        params = {"approval": scope["approval"], "job": scope["job"],
                  "attempt": scope["attempt"], "start": scope["window"].start,
                  "end": scope["window"].end,
                  "key": KR, "instrument": kr.instrument_id, "day": new_day,
                  "open": Decimal("100"), "high": Decimal("110"), "low": Decimal("90"),
                  "close": Decimal("105"), "volume": 123, "fetched": now}
        for overrides, code in (
            ({"instrument": ids["880099"]}, "MD08_F2D4_WINDOW_DENIED"),
            ({"instrument": ids["AAPL"]}, "MD08_F2D4_WINDOW_DENIED"),
            ({"approval": "wrong"}, "MD08_F2D4_WINDOW_DENIED"),
            ({"job": uuid4()}, "MD08_F2D4_WINDOW_DENIED"),
            ({"attempt": uuid4()}, "MD08_F2D4_WINDOW_DENIED"),
            ({"start": scope["window"].start + timedelta(days=1)}, "MD08_F2D4_WINDOW_DENIED"),
            ({"end": scope["window"].end - timedelta(days=1)}, "MD08_F2D4_WINDOW_DENIED"),
            ({"approval": None}, "MD08_F2D4_WINDOW_DENIED"),
            ({"job": None}, "MD08_F2D4_WINDOW_DENIED"),
            ({"attempt": None}, "MD08_F2D4_WINDOW_DENIED"),
            ({"start": None}, "MD08_F2D4_WINDOW_DENIED"),
            ({"end": None}, "MD08_F2D4_WINDOW_DENIED"),
            ({"key": "KR:880099"}, "MD08_F2C2_PILOT_DENIED"),
            ({"day": now.date() + timedelta(days=1)}, "MD08_F2C2_BAR_DENIED"),
            ({"volume": -1}, "MD08_F2C2_BAR_DENIED"),
            ({"open": Decimal("NaN")}, "MD08_F2C2_BAR_DENIED"),
            ({"fetched": now - timedelta(days=2)}, "MD08_F2C2_BAR_DENIED"),
        ):
            assert_candidate_denied(db, {**params, **overrides}, code)
        for outside in (scope["window"].start-timedelta(days=7),
                        day+timedelta(days=1)):
            # Use valid historical weekdays outside the approved window.
            while outside.weekday() >= 5:
                outside += timedelta(days=1)
            assert_candidate_denied(db, {**params, "day": outside}, "MD08_F2D4_WINDOW_DENIED")
        assert_candidate_denied(db, {**params, "key": US, "instrument": ids["AAPL"]},
                                "MD08_F2D4_WINDOW_DENIED")

    # Real committed replay preserves first fetched_at; mismatch rolls back
    # earlier insert in the same batch, even if caller commits outer transaction.
    with db.begin():
        replay = persist_restricted_reference_batch(db, kr, batch, now=now, allow_write=True, **scope_args)
        assert (replay.inserted, replay.unchanged) == (0, 1)
        mixed = DailyBarBatch(kr.identity, (replace(bar, session_date=new_day),
                                          replace(bar, close=Decimal("106"))))
        try:
            persist_restricted_reference_batch(db, kr, mixed, now=now, allow_write=True, **scope_args)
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
    # Rotate the owner-issued attempt: stale direct calls must fail even with
    # the same instrument and canonical date window; the new attempt can replay.
    rotated = {**scope, "attempt": uuid4()}
    install_fixture_scope(admin_engine, **rotated)
    with db.begin():
        assert_candidate_denied(db, params, "MD08_F2D4_WINDOW_DENIED")
        replay_params = {**params, "attempt": rotated["attempt"], "day": day}
        assert db.execute(_WRITE_BAR, replay_params).scalar_one() is False
        empty = DailyBarBatch(kr.identity, ())
        try:
            persist_restricted_reference_batch(db, kr, empty, now=now,
                                               allow_write=True, **scope_args)
        except PriceBarStorageError as exc:
            assert str(exc) == "MD08_F2D4_WINDOW_DENIED"
        else:
            raise AssertionError("stale empty batch accepted")
    # Missing and expired scopes fail even if the same write was previously valid.
    install_fixture_scope(admin_engine, **scope, expired=True)
    with db.begin():
        assert_candidate_denied(db, params, "MD08_F2D4_WINDOW_DENIED")
    with admin_engine.begin() as other:
        other.execute(text("DELETE FROM md08_restricted.approved_window"))
    with db.begin():
        assert_candidate_denied(db, params, "MD08_F2D4_WINDOW_DENIED")
    print("FOLIOSENTRY_MD08F3B1_DIRECT_SCOPE_BINDING_PASS")
    print("FOLIOSENTRY_MD08F2D4_DB_WINDOW_SCOPE_PASS")
    print("FOLIOSENTRY_MD08F2C2_RESTRICTED_SQL_AND_REPLAY_PASS")



def collector_protocol_acceptance(conn, admin_engine, directory, ids, outer_deadline):
    """One real HTTPS RAW GET over KIS relay + actual restricted PG transaction.

    Test substitutions are confined to loopback dial/resolve and fixture CA.
    The existing sealed permit, controller, lock order, linked snapshot,
    request debit and commit/progress logic are used.
    """
    import hashlib
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import json
    import ssl
    from urllib.parse import parse_qs, urlsplit

    from app import md08_c5f2b2_kis_relay as kis_relay
    from app.md08_c5f2d3_protocol import (
        ENV_INTEGRATION, FIXTURE_KEY, FIXTURE_SECRET, FIXTURE_TOKEN,
        IsolatedWindowTlsTransport,
    )
    from app.md08_https_adapter import KIS_HOSTNAME
    from app.md08_c4b_harness import QUIET, prepare_scratch_workspace, _fake_show, _valid_next_fires, _usec
    from app.md08_c4b_oneshot import snapshot_digest, hold_common_launcher_flock
    from app.md08_c5c2_host_admission import validate_host_admission, CLEANUP_RESERVE_SECONDS
    from app.md08_md06_ops_refresh import refresh_projection_and_observation
    from app.md08_collector_runtime import (
        adopt_sealed_permit_in_process, build_ops_bundle, build_pilot_approval,
        collect_one_window_ops, create_pilot_job, seal_supervisor_channel,
    )
    from app.md08_execution_safety import bind_raw_daily_request
    from app.kis_readonly import KisCredentials
    from app.kis_shared_state import ISSUE_MARKER

    env = {
        ENV_INTEGRATION: "yes",
        "FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION": "yes",
        "FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED": "yes",
        "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED": "no",
        "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED": "no",
    }
    with patch.dict(os.environ, env):
        scratch, mounts, _ = prepare_scratch_workspace(directory, now=QUIET)
        kr_next, us_next = _valid_next_fires(QUIET)
        table = _fake_show(now=QUIET, kr_next=kr_next, us_next=us_next)
        table["foliosentry-backup.timer"].update(
            ActiveState="active", SubState="waiting", UnitFileState="enabled",
            NextElapseUSecRealtime=_usec(QUIET + timedelta(hours=3)),
        )
        refresh_projection_and_observation(
            source_config_dir=scratch / "config", projection_dir=mounts.host_md06_ro,
            kis_shared_dir=mounts.host_kis_shared, lock_root=mounts.host_kis_shared,
            show=lambda unit: table[unit], now=QUIET,
        )
        with hold_common_launcher_flock(mounts.host_md08_progress):
            admission = validate_host_admission(
                mounts=mounts, run_budget_seconds=80, show=lambda unit: table[unit],
                wall_clock=lambda: QUIET, outer_deadline_monotonic=outer_deadline,
            )
        assert admission.deadline_monotonic <= outer_deadline
        snap = admission.snapshot
        approval = build_pilot_approval("synthetic-f2d3-approval")
        bundle = build_ops_bundle(
            md06_dir=mounts.host_kis_shared, progress_dir=mounts.host_md08_progress,
            md06_schedule_dir=mounts.host_md06_ro, require_split_roots=True,
            session_factory=lambda: Session(bind=conn), approval=approval,
            allow_new_token=False, outbound_https=False, clock=lambda: QUIET,
            expected_snapshot_digest=snapshot_digest(snap),
            restricted_ci_persistence=True,
        )
        # Seed only a dummy cached token in the fresh scratch ledger.
        # Token creation via HTTP is explicitly forbidden.
        fingerprint = hashlib.sha256(FIXTURE_KEY.encode()).hexdigest()
        with bundle.shared._lock():
            state = bundle.shared._read(fingerprint)
            stamp = time.time()
            state.update(token=FIXTURE_TOKEN, expires_at=stamp+3600,
                         last_token_attempt=stamp-120, last_clock=stamp,
                         requests=[stamp-120])
            bundle.shared._mark_token_attempt_once()
            bundle.shared._write(state)
        # Fixed quiet schedule clock for isolation; actual current UTC clock
        # is used by the collector's storage quality checks and PostgreSQL.
        target = datetime.now(timezone.utc).date() - timedelta(days=2)
        job = create_pilot_job(bundle.progress, approval=approval, target_end=target)
        with bundle.controller.execution_lock():
            bundle.controller.start_or_resume_wait()
        window = bundle.progress.current_window(KR)
        assert window is not None
        day = window.start
        while day.weekday() >= 5:
            day += timedelta(days=1)
        assert day <= window.end
        bound = bind_raw_daily_request(key=KR, exchange_mic="XKRX", window=window)
        attempt_id = bundle.progress.current_attempt_id(KR)
        install_fixture_scope(admin_engine, approval=approval.approval_id,
                              job=job.job_id, attempt=attempt_id, key=KR,
                              instrument=ids["005930"], target_end=target, window=window)
        observed_phases = []
        handler_stage = "NOT_ENTERED"
        payload = {"rt_cd": "0", "output2": [{
            "stck_bsop_date": day.strftime("%Y%m%d"),
            "stck_oprc": "100", "stck_hgpr": "110", "stck_lwpr": "90",
            "stck_clpr": "105", "acml_vol": "123456",
        }]}
        cert, key_file = directory / "fixture-cert.pem", directory / "fixture-key.pem"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_file), "-out", str(cert), "-days", "2",
            "-subj", "/CN=" + KIS_HOSTNAME, "-addext", "subjectAltName=DNS:" + KIS_HOSTNAME,
        ], check=True, capture_output=True, timeout=15)
        context = ssl.create_default_context(cafile=str(cert))
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(str(cert), str(key_file))
        names, requests, errors, relay_results = [], [], [], []
        server_context.set_servername_callback(lambda sock, name, ctx: names.append(name))

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                nonlocal handler_stage
                try:
                    handler_stage = "REQUEST_BINDING"
                    url = urlsplit(self.path)
                    assert url.path == bound.path
                    assert parse_qs(url.query, keep_blank_values=True) == {
                        k: [v] for k, v in bound.params.items()
                    }
                    assert self.headers["Host"] == KIS_HOSTNAME + ":9443"
                    assert self.headers["Authorization"] == "Bearer " + FIXTURE_TOKEN
                    assert self.headers["tr_id"] == bound.tr_id
                    # The controller records INTENT_RECORDED before HTTP;
                    # REQUEST_ATTEMPTED is recorded on return/failure, not
                    # while the provider is still responding.
                    handler_stage = "DURABLE_DEBIT"
                    ledger = json.loads((mounts.host_kis_shared / "kis-shared-state.json").read_text())
                    assert len(ledger["requests"]) == 2
                    handler_stage = "DURABLE_INTENT"
                    progress = json.loads((mounts.host_md08_progress / state_filename).read_text())
                    current = progress["instruments"][KR]
                    assert progress["job"]["job_id"] == job.job_id
                    assert current["http_intent_phase"] == "INTENT_RECORDED"
                    assert current["http_intent_attempt_id"] == attempt_id
                    assert current["http_intent_window_index"] == current["next_window_index"] == 0
                    assert current["windows_done"] == 0
                    observed_phases.append("INTENT_RECORDED")
                    requests.append("GET")
                    handler_stage = "RESPONSE"

                    raw = json.dumps(payload).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(raw)
                    handler_stage = "RESPONSE_SENT"
                except BaseException as exc:
                    errors.append(exc)
                    self.send_error(500)

        # The progress filename is fixed by the existing store contract;
        # discover through the exported constant (no private values printed).
        from app import md08_progress_store
        state_filename = md08_progress_store.STATE_FILE
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.timeout = 8
            port = server.server_port
            server.socket = server_context.wrap_socket(server.socket, server_side=True)
            server_thread = threading.Thread(target=server.handle_request, daemon=True)
            deadline = min(time.monotonic() + 20, admission.deadline_monotonic - CLEANUP_RESERVE_SECONDS)
            kis = kis_relay.KisFixedRelay(directory=directory, deadline=deadline,
                                         limits=RelayLimits(max_connections=1, idle_seconds=8))
            def dial(ip, until):
                assert ip == "127.0.0.1"
                raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    raw.settimeout(min(2, until-time.monotonic()))
                    raw.connect(("127.0.0.1", port))
                    return raw
                except BaseException:
                    raw.close()
                    raise
            def serve():
                try:
                    relay_results.append(kis.serve_one())
                except BaseException as exc:
                    errors.append(exc)
            with patch.object(kis_relay, "_require_live_gate", lambda: None), \
                    patch.object(kis_relay, "_resolve_kis", lambda until: ("127.0.0.1",)), \
                    patch.object(kis_relay, "_dial_kis", dial), \
                    patch.object(kis_relay, "KIS_PORT", port):
                with kis:
                    server_thread.start()
                    relay_thread = threading.Thread(target=serve, daemon=True)
                    relay_thread.start()
                    try:
                        transport = IsolatedWindowTlsTransport(
                            directory=directory, key=KR, window=window,
                            deadline=deadline, context=context,
                        )
                        channel = seal_supervisor_channel(approval=approval, allow_synthetic=True)
                        permit = adopt_sealed_permit_in_process(channel, approval=approval)
                        original_persist = bundle.collector._persist_batch

                        def observe_before_persist(bound, batch, *, now):
                            # Existing collector must mark the same attempt
                            # before writing anything. Do not mutate progress
                            # or substitute the actual restricted persistence.
                            current = json.loads((mounts.host_md08_progress / state_filename).read_text())["instruments"][KR]
                            assert current["http_intent_phase"] == "REQUEST_ATTEMPTED"
                            assert current["http_intent_attempt_id"] == attempt_id
                            assert current["http_intent_window_index"] == current["next_window_index"] == 0
                            assert current["windows_done"] == 0
                            observed_phases.append("REQUEST_ATTEMPTED")
                            return original_persist(bound, batch, now=now)

                        with patch.object(bundle.collector, "_persist_batch", observe_before_persist):
                            result = collect_one_window_ops(
                                bundle, KR, credentials=KisCredentials(FIXTURE_KEY, FIXTURE_SECRET),
                                supervisor_permit=permit, transport=transport,
                            )
                        assert observed_phases == ["INTENT_RECORDED", "REQUEST_ATTEMPTED"]
                        assert result.progress.http_intent_phase == "NONE"

                        assert (result.inserted, result.unchanged) == (1, 0)
                        assert result.progress.windows_done == 1
                        assert result.progress.job_id == job.job_id
                        assert result.coverage_verified is False and result.history_end_proven is False
                        assert (mounts.host_kis_shared / ISSUE_MARKER).is_file()
                    except Exception:
                        # Safe fixed fixture stages only; no tokens, SQL,
                        # request headers, response body or exception details.
                        print("MD08F2D3_FIXTURE_STAGE=" + handler_stage, flush=True)
                        print("MD08F2D3_FIXTURE_PHASES=" + ",".join(observed_phases), flush=True)
                        raise
                    finally:
                        relay_thread.join(22)
                        server_thread.join(10)
                    assert not relay_thread.is_alive() and not server_thread.is_alive()
                    assert not errors, errors
                    assert requests == ["GET"] and names == [KIS_HOSTNAME]
                    assert len(relay_results) == 1 and relay_results[0].client_bytes > 0
        with admin_engine.connect() as other:
            stored = other.execute(text("""
                SELECT price_basis, source, quality_status, is_final, source_observed_at, close
                FROM public.price_bar WHERE instrument_id=:id AND session_date=:day
            """), {"id": ids["005930"], "day": day}).one()
            assert tuple(stored) == ("RAW", "KIS", "PARTIAL", False, None, Decimal("105"))
        assert bundle.progress.load_progress(US).windows_done == 0
    print("FOLIOSENTRY_MD08F2D3_COLLECTOR_TLS_DB_PROGRESS_PASS")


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
        outer_deadline = time.monotonic()+100
        obj = relay.PostgresFixedRelay(directory=root, pin=pin,
                                       deadline=outer_deadline,
                                       limits=RelayLimits(max_connections=3, idle_seconds=10))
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
                for _ in range(3):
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
                    # Hold one physical connection for all checks, despite
                    # multiple transactions, so one relay connection suffices.
                    with restricted_engine.connect() as conn:
                        with Session(bind=conn) as session:
                            run_role_checks(session, admin_engine, ids)
                    from app.md08_c5f2d4_worker_db import open_ci_worker_connection
                    from app.md08_c5f2d3_protocol import ENV_INTEGRATION
                    with patch.dict(os.environ, {
                        ENV_INTEGRATION: "yes",
                        "FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION": "yes",
                        "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED": "no",
                    }):
                        with open_ci_worker_connection(
                            directory=root, secret_directory=root, deadline=outer_deadline,
                        ) as conn:
                            collector_protocol_acceptance(conn, admin_engine, root, ids, outer_deadline)
                    print("FOLIOSENTRY_MD08F2D4_WORKER_SECRET_UNIX_DB_PASS")
                finally:
                    restricted_engine.dispose()
                    worker.join(105)
                assert not worker.is_alive()
                assert not errors, errors
                assert len(results) == 3 and len(dials) == 3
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
            # Fixture only: PUBLIC grants also apply to the two new roles.
            admin.execute("REVOKE EXECUTE ON ALL ROUTINES IN SCHEMA public FROM PUBLIC")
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
                    OR roleid IN (SELECT oid FROM pg_roles WHERE rolname IN (%s,%s))
            """, (DEFINER_ROLE, WORKER_ROLE, DEFINER_ROLE, WORKER_ROLE)).fetchone() == (0,)
            # Verify effective privileges rather than direct grants alone.
            for role in (DEFINER_ROLE, WORKER_ROLE):
                assert admin.execute("""
                    SELECT has_schema_privilege(%s, 'md08_restricted', 'CREATE'),
                           has_schema_privilege(%s, 'public', 'CREATE'),
                           has_database_privilege(%s, current_database(), 'TEMP')
                """, (role, role, role)).fetchone() == (False, False, False)
                for table in ("price_bar_conflict", "price_bar_conflict_resolution",
                              "auth_owner", "auth_session"):
                    assert admin.execute("""
                        SELECT has_table_privilege(%s, %s, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'),
                               has_any_column_privilege(%s, %s, 'SELECT,INSERT,UPDATE,REFERENCES')
                    """, (role, "public."+table, role, "public."+table)).fetchone() == (False, False)
                assert admin.execute("""
                    SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                    WHERE n.nspname='public' AND has_function_privilege(%s, p.oid, 'EXECUTE')
                """, (role,)).fetchone() == (0,)
            assert admin.execute("""
                SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                WHERE n.nspname='md08_restricted' AND p.prosecdef
                  AND pg_get_userbyid(p.proowner)=%s
                  AND has_function_privilege(%s, p.oid, 'EXECUTE')
                  AND NOT EXISTS (SELECT 1 FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                                  WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
            """, (DEFINER_ROLE, WORKER_ROLE)).fetchone() == (2,)
            assert admin.execute("""
                SELECT has_table_privilege(%s, 'public.price_bar', 'SELECT'),
                       has_table_privilege(%s, 'public.price_bar', 'INSERT'),
                       has_table_privilege(%s, 'public.price_bar', 'UPDATE,DELETE,TRUNCATE'),
                       has_any_column_privilege(%s, 'public.price_bar', 'SELECT,INSERT,UPDATE,REFERENCES')
            """, (DEFINER_ROLE, DEFINER_ROLE, DEFINER_ROLE, WORKER_ROLE)).fetchone() == (True, True, False, False)
            print("FOLIOSENTRY_MD08F3B1_EFFECTIVE_ACL_PASS")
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
