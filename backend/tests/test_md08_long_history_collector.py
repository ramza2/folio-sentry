"""MD08C2 collector safety tests (synthetic + local mock HTTP).

FakeStore is synthetic — not PostgreSQL commit proof.
Isolated PostgreSQL: ``scripts/test_md08c2_persist_isolated_ci.py`` (CI).
No live KIS, tokens, or ops DB.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.kis_readonly import KR_DAILY_PATH, TOKEN_PATH, KisCredentials, KisHttpsTransport
from app.kis_shared_state import KisSharedState, MIN_QUOTE_GAP
from app.md08_execution_safety import (
    C1_PRECALL_TIMEOUT_IS_NOT_IN_FLIGHT_PASS,
    ENV_ENABLED,
    ExecutionSafetyError,
    Md08ExecutionSafetyController,
)
from app.md08_long_history_collector import (
    C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED,
    C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED,
    ENFORCED_TIMEOUT_KIND,
    LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE,
    PHASE_TIMEOUTS_ENFORCED,
    PILOT_DB_IDENTITIES,
    BoundPilotInstrument,
    CancellableLoopbackHttpTransport,
    CollectorError,
    CooperativeCancelTransport,
    FiniteInFlightTransport,
    Md08LongHistoryCollector,
    POLICY_VERSION,
    _PersistHooks,
    assert_c2_does_not_alone_authorize_live,
    bind_pilot_instrument,
    live_activation_timeouts_ready,
    ops_live_https_authorized,
    parse_and_validate_window_batch,
    require_synthetic_transport,
    wrap_finite_in_flight,
)
from app.md08_long_history_planner import (
    AUTO_REQUEST_CAP,
    MD08C_CONTRACT,
    CalendarWindow,
    Md06ScheduleInput,
    PilotApproval,
    classify_provider_reply_coverage,
    plan_instrument,
)
from app.md08_progress_store import (
    MAX_HTTP_WINDOW_REPLAYS,
    Md08ProgressStore,
    ProgressStoreError,
    instrument_key,
)
from app.price_repository import PriceBarStorageError, PriceBarWriteResult

APPROVAL = PilotApproval(
    scope="PILOT_1Y_005930_AAPL",
    approval_id="owner-pilot-1y-001",
    approved_depth="1Y",
    approved_instruments=(("KR", "005930"), ("US", "AAPL")),
)
KEY = KisCredentials("synthetic-appkey", "synthetic-appsecret")
KR_KEY = instrument_key("KR", "005930")
US_KEY = instrument_key("US", "AAPL")
KR_ID = uuid4()
US_ID = uuid4()
QUIET = datetime(2026, 12, 1, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))
FETCHED = datetime(2026, 12, 1, 1, 0, tzinfo=ZoneInfo("UTC"))


class Clock:
    def __init__(self, value: datetime):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds: float):
        self.value = self.value + timedelta(seconds=seconds)


class Mono:
    def __init__(self, start: float = 1000.0):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, seconds: float):
        self.value += seconds


def _kr_row(day: date, close: str = "71000"):
    return {
        "stck_bsop_date": day.strftime("%Y%m%d"),
        "stck_oprc": "70000", "stck_hgpr": "72000",
        "stck_lwpr": "69000", "stck_clpr": close, "acml_vol": "1",
    }


def _us_row(day: date, close: str = "190.5"):
    return {
        "xymd": day.strftime("%Y%m%d"),
        "open": "189.0", "high": "191.0", "low": "188.0",
        "clos": close, "tvol": "1000",
    }


def _weekdays(start: date, end: date) -> list[date]:
    days = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


class StubTransport:
    """Synthetic cancellable transport for unit tests."""

    md08c2_synthetic_transport = True
    md08c2_cancellable = True

    def __init__(self, payload=None, *, delay: float = 0.0, real_sleep: bool = False):
        self.calls: list[tuple[str, str]] = []
        self.payload = payload
        self.delay = delay
        self.real_sleep = real_sleep
        self._cancel = threading.Event()

    def attach_cancel_event(self, event: threading.Event) -> None:
        self._cancel = event

    def cancel_in_flight(self) -> None:
        self._cancel.set()

    def __call__(self, method, path, headers, params=None, body=None):
        self.calls.append((method, path))
        if self.delay > 0:
            end = time.monotonic() + self.delay
            while time.monotonic() < end:
                if self._cancel.is_set():
                    raise CollectorError("MD08_C2_TRANSPORT_CANCELLED")
                time.sleep(0.01 if self.real_sleep else 0.001)
                if not self.real_sleep:
                    # Cooperative fast-forward for non-HTTP unit paths.
                    break
            if self._cancel.is_set():
                raise CollectorError("MD08_C2_TRANSPORT_CANCELLED")
            if not self.real_sleep and self.delay > 0:
                # Simulate overrun for FiniteInFlightTransport join tests via mono.
                pass
        if path == TOKEN_PATH:
            return {"access_token": "synthetic-token-123456", "expires_in": 86400}
        if self.payload is not None:
            return self.payload
        return {"rt_cd": "0", "output2": [_kr_row(date(2026, 11, 19))]}


class MonoAwareDelayedTransport(StubTransport):
    """Advances a Mono clock during delay so join(timeout) expires without wall sleep."""

    def __init__(self, payload=None, *, delay: float, mono: Mono):
        super().__init__(payload, delay=delay, real_sleep=False)
        self.mono = mono

    def __call__(self, method, path, headers, params=None, body=None):
        self.calls.append((method, path))
        # Hold the worker alive past the FiniteInFlight join timeout by sleeping
        # a little while mono already advanced past deadline on the caller side.
        # Caller join uses wall time; we sleep wall time briefly and cancel exits.
        end = time.monotonic() + min(self.delay, 2.0)
        while time.monotonic() < end:
            if self._cancel.is_set():
                raise CollectorError("MD08_C2_TRANSPORT_CANCELLED")
            time.sleep(0.02)
        if self._cancel.is_set():
            raise CollectorError("MD08_C2_TRANSPORT_CANCELLED")
        if path == TOKEN_PATH:
            return {"access_token": "synthetic-token-123456", "expires_in": 86400}
        return self.payload or {"rt_cd": "0", "output2": []}


def _sched(market, *, targets=2, window=False, timer=False, lock=False, fire=None,
           clarity="KNOWN"):
    return Md06ScheduleInput(
        market=market,
        in_collection_window=window,
        timer_active=timer,
        collector_lock_held=lock,
        active_target_count=targets,
        schedule_clarity=clarity,
        next_timer_fire_at=fire,
    )


def _provider(kr=None, us=None):
    return lambda: (kr or _sched("KR"), us or _sched("US"))


def _private_dirs(tmp_path: Path):
    md06 = tmp_path / "md06"
    md08 = tmp_path / "md08"
    md06.mkdir(parents=True, mode=0o700)
    md08.mkdir(parents=True, mode=0o700)
    return md06, md08


def _plans(end: date = date(2026, 12, 1)):
    return (
        plan_instrument("KR", "005930", target_end=end, depth="1Y", approval=APPROVAL),
        plan_instrument("US", "AAPL", target_end=end, depth="1Y", approval=APPROVAL),
    )


def _bindings():
    return {
        KR_KEY: BoundPilotInstrument(
            key=KR_KEY, instrument_id=KR_ID, identity=PILOT_DB_IDENTITIES[KR_KEY],
        ),
        US_KEY: BoundPilotInstrument(
            key=US_KEY, instrument_id=US_ID, identity=PILOT_DB_IDENTITIES[US_KEY],
        ),
    }


class FakeStore:
    """Synthetic persist — NOT a verified PostgreSQL commit/rollback proof."""

    is_verified_database_commit = False

    def __init__(self):
        self.rows: dict[tuple[str, date], object] = {}
        self.commits = 0
        self.rollbacks = 0
        self.writes = 0
        self.conflict = False
        self.empty_commits = 0

    def persist(self, bound, batch, *, now):
        self.writes += 1
        if self.conflict:
            self.rollbacks += 1
            raise PriceBarStorageError("PRICE_BAR_CONFLICT_NEEDS_REVIEW")
        inserted = unchanged = 0
        for bar in batch.bars:
            key = (bound.key, bar.session_date)
            if key in self.rows:
                if self.rows[key] == (bar.open, bar.high, bar.low, bar.close, bar.volume):
                    unchanged += 1
                else:
                    self.rollbacks += 1
                    raise PriceBarStorageError("PRICE_BAR_CONFLICT_NEEDS_REVIEW")
            else:
                self.rows[key] = (bar.open, bar.high, bar.low, bar.close, bar.volume)
                inserted += 1
        self.commits += 1
        return PriceBarWriteResult(inserted=inserted, unchanged=unchanged)

    def empty_commit(self):
        self.empty_commits += 1
        self.commits += 1


def _harness(tmp_path: Path, *, enabled=True, overall_timeout=15.0, hooks=None,
             stop_on_empty=False, fake: FakeStore | None = None, max_windows=1):
    md06, md08 = _private_dirs(tmp_path)
    wall = Clock(QUIET)
    mono = Mono()
    shared = KisSharedState(md06, clock=lambda: wall().timestamp(), request_cap=AUTO_REQUEST_CAP)
    store = Md08ProgressStore(md08, clock=wall)
    store.create_job(approval=APPROVAL, plans=_plans())
    ctrl = Md08ExecutionSafetyController(
        md06_state_dir=md06,
        progress_store=store,
        shared_state=shared,
        enabled=enabled,
        allow_new_token=True,
        approval=APPROVAL,
        clock=wall,
        request_cap=AUTO_REQUEST_CAP,
        max_windows_per_slice=max_windows,
        slice_wall_seconds=600.0,
        transport_timeout_seconds=overall_timeout,
        sleeper=lambda _s: None,
        mono_clock=mono,
    )
    bindings = _bindings()
    fake = fake or FakeStore()
    collector = Md08LongHistoryCollector(
        controller=ctrl,
        progress_store=store,
        resolve_instrument=lambda key: bindings[key],
        approval=APPROVAL,
        persist_batch=fake.persist,
        empty_commit=fake.empty_commit,
        enabled=enabled,
        overall_timeout_seconds=overall_timeout,
        mono_clock=mono,
        wall_clock=lambda: FETCHED,
        stop_on_empty=stop_on_empty,
        hooks=hooks,
    )
    return collector, ctrl, store, shared, wall, mono, fake, bindings


def _payload_for_window(market: str, window: CalendarWindow, *, full=True):
    days = _weekdays(window.start, window.end)
    if not full and days:
        days = days[: max(1, len(days) // 4)]
    if market == "KR":
        rows = [_kr_row(d) for d in days]
    else:
        rows = [_us_row(d) for d in days]
    return {"rt_cd": "0", "output2": rows}


# --- Contract / live gate ---

def test_c2_timeout_implemented_c3_timeout_ready_but_ops_live_default_off():
    assert C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED is True
    assert C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED is True
    assert LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE is False
    assert live_activation_timeouts_ready() is True
    assert ops_live_https_authorized() is False  # default env off
    assert_c2_does_not_alone_authorize_live()
    assert C1_PRECALL_TIMEOUT_IS_NOT_IN_FLIGHT_PASS is True
    assert MD08C_CONTRACT.c2_alone_does_not_authorize_live is True
    assert MD08C_CONTRACT.c3_process_hard_timeout_implemented is True
    assert MD08C_CONTRACT.c3_ops_live_requires_separate_owner_approval is True
    assert POLICY_VERSION == "MD08C2_COLLECTOR_V1"


def test_live_kis_https_transport_blocked_until_c3():
    with pytest.raises(CollectorError, match="MD08_C2_LIVE_HTTPS_BLOCKED_UNTIL_C3"):
        require_synthetic_transport(KisHttpsTransport(timeout=5.0))
    with pytest.raises(CollectorError, match="MD08_C2_LIVE_HTTPS_BLOCKED_UNTIL_C3"):
        wrap_finite_in_flight(KisHttpsTransport(timeout=5.0), overall_timeout_seconds=2.0)


def test_non_synthetic_transport_rejected():
    class Plain:
        def __call__(self, *a, **k):
            return {}

    with pytest.raises(CollectorError, match="MD08_C2_SYNTHETIC_TRANSPORT_REQUIRED"):
        require_synthetic_transport(Plain())


def test_default_off_zero_outbound(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(ENV_ENABLED, raising=False)
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(
        tmp_path, enabled=False,
    )
    stub = StubTransport()
    assert collector.enabled is False
    assert collector.live_activation_allowed is False
    with pytest.raises(CollectorError, match="MD08_C2_DISABLED"):
        collector.collect_current_window(
            KR_KEY, credentials=KEY, transport=stub,
            schedule_provider=_provider(), live_enabled=True,
        )
    assert stub.calls == []
    assert fake.writes == 0
    with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_DISABLED"):
        with ctrl.execution_lock():
            pass


def test_empty_commit_required_without_session_or_callback(tmp_path: Path):
    md06, md08 = _private_dirs(tmp_path)
    wall = Clock(QUIET)
    shared = KisSharedState(md06, clock=lambda: wall().timestamp())
    store = Md08ProgressStore(md08, clock=wall)
    store.create_job(approval=APPROVAL, plans=_plans())
    ctrl = Md08ExecutionSafetyController(
        md06_state_dir=md06, progress_store=store, shared_state=shared,
        enabled=True, allow_new_token=True, approval=APPROVAL, clock=wall,
        sleeper=lambda _s: None,
    )
    with pytest.raises(CollectorError, match="MD08_C2_PERSIST_REQUIRED|MD08_C2_EMPTY_COMMIT"):
        Md08LongHistoryCollector(
            controller=ctrl, progress_store=store,
            resolve_instrument=lambda k: _bindings()[k],
            approval=APPROVAL, enabled=True,
        )


# --- Identity ---

def test_bind_pilot_accepts_only_fixed_identities():
    ok = bind_pilot_instrument(
        key=KR_KEY, instrument_id=KR_ID, market="KR", exchange_mic="XKRX",
        symbol="005930", currency="KRW", active=True,
    )
    assert ok.target_span_days == 365
    with pytest.raises(CollectorError, match="MD08_C2_INSTRUMENT_OUTSIDE_PILOT"):
        bind_pilot_instrument(
            key="KR:000660", instrument_id=uuid4(), market="KR", exchange_mic="XKRX",
            symbol="000660", currency="KRW", active=True,
        )
    with pytest.raises(CollectorError, match="MD08_C2_INSTRUMENT_IDENTITY_MISMATCH"):
        bind_pilot_instrument(
            key=US_KEY, instrument_id=US_ID, market="US", exchange_mic="XNYS",
            symbol="AAPL", currency="USD", active=True,
        )


# --- Parse ---

def test_parse_us_older_bymd_filtered_after_end_rejected():
    window = CalendarWindow(start=date(2026, 11, 17), end=date(2026, 11, 19))
    us_id = PILOT_DB_IDENTITIES[US_KEY]
    mixed = parse_and_validate_window_batch(
        {"rt_cd": "0", "output2": [
            _us_row(date(2026, 11, 10)),
            _us_row(date(2026, 11, 19)),
        ]},
        identity=us_id, window=window, fetched_at=FETCHED,
    )
    assert [b.session_date for b in mixed.bars] == [date(2026, 11, 19)]

    with pytest.raises(CollectorError, match="MD08_C2_DATE_AFTER_WINDOW_END"):
        parse_and_validate_window_batch(
            {"rt_cd": "0", "output2": [
                _us_row(date(2026, 11, 19)),
                _us_row(date(2026, 11, 20)),
            ]},
            identity=us_id, window=window, fetched_at=FETCHED,
        )

    kr_id = PILOT_DB_IDENTITIES[KR_KEY]
    with pytest.raises(CollectorError, match="MD08_C2_DATE_OUT_OF_WINDOW"):
        parse_and_validate_window_batch(
            {"rt_cd": "0", "output2": [_kr_row(date(2026, 11, 10))]},
            identity=kr_id, window=window, fetched_at=FETCHED,
        )

    bad = _kr_row(date(2026, 11, 19))
    bad["stck_lwpr"] = "80000"
    with pytest.raises(CollectorError, match="MD08_C2_PARSE_REJECTED|MD08_C2_OHLCV"):
        parse_and_validate_window_batch(
            {"rt_cd": "0", "output2": [bad]},
            identity=kr_id, window=window, fetched_at=FETCHED,
        )


# --- In-flight timeout + cancel / worker exit ---

def test_finite_in_flight_timeout_cancels_and_terminates_worker():
    inner = MonoAwareDelayedTransport(delay=2.0, mono=Mono())
    wrapped = FiniteInFlightTransport(
        CooperativeCancelTransport(inner),
        overall_deadline_mono=time.monotonic() + 0.15,
        connect_timeout=1.0, response_timeout=1.0, body_timeout=1.0,
        termination_grace_seconds=2.0,
    )
    with pytest.raises(CollectorError, match="MD08_C2_TRANSPORT_TIMEOUT|MD08_C2_TRANSPORT_CANCELLED"):
        wrapped("GET", KR_DAILY_PATH, {}, params={"a": "1"})
    assert wrapped.worker_terminated_after_timeout is True
    assert inner._cancel.is_set()
    assert wrapped.enforced_timeout_kind == ENFORCED_TIMEOUT_KIND == "OVERALL_DEADLINE"
    assert wrapped.phase_timeouts_enforced is PHASE_TIMEOUTS_ENFORCED is False
    assert wrapped.cancel_unresponsive_requires_c3_process_isolation is True


def test_cancel_unresponsive_never_returns_while_worker_alive():
    """C2 must not raise WORKER_NOT_TERMINATED (would release flocks) while alive."""

    class IgnoreCancelTransport:
        md08c2_synthetic_transport = True
        md08c2_cancellable = True

        def __init__(self):
            self.release = threading.Event()
            self.cancel_calls = 0

        def cancel_in_flight(self) -> None:
            self.cancel_calls += 1
            # Intentionally ignore — worker keeps running until release.

        def __call__(self, method, path, headers, params=None, body=None):
            while not self.release.wait(0.05):
                pass
            if path == TOKEN_PATH:
                return {"access_token": "synthetic-token-123456", "expires_in": 86400}
            return {"rt_cd": "0", "output2": []}

    inner = IgnoreCancelTransport()
    wrapped = FiniteInFlightTransport(
        inner,
        overall_deadline_mono=time.monotonic() + 0.1,
        connect_timeout=1.0, response_timeout=1.0, body_timeout=1.0,
        termination_grace_seconds=0.15,
    )
    box: dict[str, object] = {}

    def run() -> None:
        try:
            wrapped("GET", KR_DAILY_PATH, {}, params={"a": "1"})
        except BaseException as exc:  # noqa: BLE001
            box["err"] = exc

    thread = threading.Thread(target=run, name="md08c2-unresponsive-test")
    thread.start()
    time.sleep(0.45)  # past overall + grace
    assert thread.is_alive(), "must keep waiting — not raise while worker lives"
    assert wrapped.cancel_unresponsive_observed is True
    assert inner.cancel_calls >= 1
    inner.release.set()
    thread.join(3.0)
    assert not thread.is_alive()
    assert wrapped.worker_terminated_after_timeout is True
    err = box.get("err")
    assert isinstance(err, CollectorError)
    assert "MD08_C2_TRANSPORT_TIMEOUT" in str(err)
    assert "WORKER_NOT_TERMINATED" not in str(err)


def test_cancel_exception_still_waits_for_worker_exit():
    """cancel_in_flight exceptions must not abort wait-for-exit / flock safety."""

    class RaisingCancelTransport:
        md08c2_synthetic_transport = True
        md08c2_cancellable = True

        def __init__(self):
            self._started = threading.Event()

        def cancel_in_flight(self) -> None:
            raise RuntimeError("synthetic cancel boom")

        def __call__(self, method, path, headers, params=None, body=None):
            self._started.set()
            time.sleep(0.35)  # outlive overall join; ignore cancel
            return {"rt_cd": "0", "output2": []}

    inner = RaisingCancelTransport()
    wrapped = FiniteInFlightTransport(
        inner,
        overall_deadline_mono=time.monotonic() + 0.1,
        connect_timeout=1.0, response_timeout=1.0, body_timeout=1.0,
        termination_grace_seconds=0.2,
    )
    with pytest.raises(CollectorError, match="MD08_C2_TRANSPORT_TIMEOUT"):
        wrapped("GET", KR_DAILY_PATH, {}, params={"a": "1"})
    assert wrapped.worker_terminated_after_timeout is True
    assert inner._started.is_set()


def test_nested_progress_hold_lock_forbidden(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        with store.hold_lock():
            with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_LOCK_REENTRY"):
                with store.hold_lock():
                    pass


def test_mock_http_delayed_headers_body_trickle_timeout():
    started = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            started.set()
            time.sleep(0.05)  # delayed headers
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            body = b'{"rt_cd":"0","output2":[]}'
            for i in range(len(body)):
                self.wfile.write(body[i:i + 1])
                self.wfile.flush()
                time.sleep(0.08)  # trickle body past overall timeout

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"access_token":"synthetic-token-123456","expires_in":86400}')

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        loopback = CancellableLoopbackHttpTransport("127.0.0.1", port, timeout=5.0)
        wrapped = wrap_finite_in_flight(loopback, overall_timeout_seconds=0.25)
        with pytest.raises(CollectorError, match="MD08_C2_TRANSPORT_TIMEOUT|MD08_C2_TRANSPORT_CANCELLED|MD08_C2_TRANSPORT_FAILED"):
            wrapped("GET", "/slow", {"content-type": "application/json"})
        assert wrapped.worker_terminated_after_timeout is True
        assert started.wait(2.0)
    finally:
        server.shutdown()


# --- Happy path / empty / conflict ---

def test_kr_store_and_advance(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        window = store.current_window(KR_KEY)
        stub = StubTransport(_payload_for_window("KR", window))
        result = collector.collect_current_window(
            KR_KEY, credentials=KEY, transport=stub,
            schedule_provider=_provider(), live_enabled=True,
        )
    assert result.coverage_verified is False
    assert result.history_end_proven is False
    assert result.counts_are_exact_first_insert is False
    assert result.empty_commit_is_verified_db_commit is False
    assert fake.is_verified_database_commit is False
    assert store.load_progress(KR_KEY).windows_done == 1


def test_us_older_bymd_not_stored(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        us_window = store.current_window(US_KEY)
        rows = [_us_row(d) for d in _weekdays(us_window.start, us_window.end)[:5]]
        rows.insert(0, _us_row(us_window.start - timedelta(days=30)))
        stub = StubTransport({"rt_cd": "0", "output2": rows})
        collector.collect_current_window(
            US_KEY, credentials=KEY, transport=stub,
            schedule_provider=_provider(), live_enabled=True,
        )
    assert all(us_window.start <= d <= us_window.end for _, d in fake.rows)


def test_empty_response_explicit_empty_commit_contract(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        stub = StubTransport({"rt_cd": "0", "output2": []})
        result = collector.collect_current_window(
            KR_KEY, credentials=KEY, transport=stub,
            schedule_provider=_provider(), live_enabled=True,
        )
    assert result.outcome == "EMPTY_ADVANCED_UNVERIFIED"
    assert fake.empty_commits == 1
    assert result.history_end_proven is False
    code, verified = classify_provider_reply_coverage(
        market="KR", window=result.window, returned_row_count=0,
    )
    assert code == "UNVERIFIED_COVERAGE_EMPTY" and verified is False


def test_conflict_full_rollback(tmp_path: Path):
    fake = FakeStore()
    fake.conflict = True
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(
        tmp_path, fake=fake,
    )
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        window = store.current_window(KR_KEY)
        stub = StubTransport(_payload_for_window("KR", window))
        result = collector.collect_current_window(
            KR_KEY, credentials=KEY, transport=stub,
            schedule_provider=_provider(), live_enabled=True,
        )
    assert result.outcome == "CONFLICT_ROLLED_BACK"
    assert fake.rollbacks == 1
    assert store.load_progress(KR_KEY).windows_done == 0


def test_cancel_race_before_persist(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)

    def cancel_after_commit():
        ctrl.cancel(reason="MD08_CANCELLED_BY_OWNER")

    hooks = _PersistHooks(after_commit_before_progress=cancel_after_commit)
    collector2, ctrl2, store2, shared2, wall2, mono2, fake2, _ = _harness(
        tmp_path / "cancel", hooks=hooks,
    )
    with ctrl2.execution_lock():
        ctrl2.start_or_resume_wait()
        window = store2.current_window(KR_KEY)
        stub = StubTransport(_payload_for_window("KR", window))
        with pytest.raises(CollectorError, match="MD08_C2_JOB_NOT_RUNNING|MD08_C2_CANCELLED|MD08"):
            collector2.collect_current_window(
                KR_KEY, credentials=KEY, transport=stub,
                schedule_provider=_provider(), live_enabled=True,
            )


def test_same_window_idempotent_reprocess_after_progress_failure(tmp_path: Path):
    boom = {"n": 0}

    def after_commit():
        boom["n"] += 1
        if boom["n"] == 1:
            raise CollectorError("MD08_C2_INJECTED_CRASH_AFTER_COMMIT")

    hooks = _PersistHooks(after_commit_before_progress=after_commit)
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(
        tmp_path, hooks=hooks, max_windows=2,
    )
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        window = store.current_window(KR_KEY)
        stub = StubTransport(_payload_for_window("KR", window))
        with pytest.raises(CollectorError, match="MD08_C2_INJECTED_CRASH_AFTER_COMMIT"):
            collector.collect_current_window(
                KR_KEY, credentials=KEY, transport=stub,
                schedule_provider=_provider(), live_enabled=True,
            )
        assert store.load_progress(KR_KEY).windows_done == 0
        ctrl.recover_stale_running(KR_KEY)
        wall.advance(MIN_QUOTE_GAP + 0.05)
        mono.advance(MIN_QUOTE_GAP + 0.05)
        result = collector.collect_current_window(
            KR_KEY, credentials=KEY, transport=StubTransport(
                _payload_for_window("KR", window),
            ),
            schedule_provider=_provider(), live_enabled=True,
        )
    assert result.counts_are_exact_first_insert is False
    assert store.load_progress(KR_KEY).windows_done == 1


def test_budget_and_md06_priority(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        shared.call_quote(
            KEY, stub, path=KR_DAILY_PATH, tr_id="FHKST03010100",
            params={"a": "1"}, live_enabled=True, allow_new_token=True,
        )
        for i in range(38):
            wall.advance(MIN_QUOTE_GAP + 0.01)
            mono.advance(MIN_QUOTE_GAP + 0.01)
            shared.call_quote(
                KEY, stub, path=KR_DAILY_PATH, tr_id="FHKST03010100",
                params={"a": str(i)}, live_enabled=True, allow_new_token=False,
            )
        wall.advance(MIN_QUOTE_GAP + 0.01)
        mono.advance(MIN_QUOTE_GAP + 0.01)
        with pytest.raises(CollectorError, match="MD08_USED_AT_OR_ABOVE_SPEND_CAP|MD08_BUDGET"):
            collector.collect_current_window(
                KR_KEY, credentials=KEY, transport=StubTransport(),
                schedule_provider=_provider(), live_enabled=True,
            )

    collector2, ctrl2, store2, shared2, wall2, mono2, fake2, _ = _harness(tmp_path / "md06")
    wall2.value = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    with ctrl2.execution_lock():
        ctrl2.start_or_resume_wait()
        with pytest.raises(CollectorError, match="MD08_MD06_WINDOW_OPEN|MD08"):
            collector2.collect_current_window(
                KR_KEY, credentials=KEY, transport=StubTransport(),
                schedule_provider=_provider(kr=_sched("KR", window=True)),
                live_enabled=True,
            )


def test_fakestore_not_db_proof_marker():
    fake = FakeStore()
    assert fake.is_verified_database_commit is False
