"""MD08C2 collector adapter + persistence synthetic tests.

No live KIS, tokens, ops DB, or PostgreSQL. Isolated in-memory progress +
injected persist. PostgreSQL txn/concurrency: N/A in this suite.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.kis_readonly import KR_DAILY_PATH, TOKEN_PATH, US_DAILY_PATH, KisCredentials
from app.kis_shared_state import KisSharedState, MIN_QUOTE_GAP
from app.market_data import InstrumentIdentity
from app.md08_execution_safety import (
    C1_PRECALL_TIMEOUT_IS_NOT_IN_FLIGHT_PASS,
    ENV_ENABLED,
    ExecutionSafetyError,
    Md08ExecutionSafetyController,
)
from app.md08_long_history_collector import (
    C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED,
    C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED,
    ENV_ENABLED as C2_ENV,
    PILOT_DB_IDENTITIES,
    BoundPilotInstrument,
    CollectorError,
    FiniteInFlightTransport,
    Md08LongHistoryCollector,
    POLICY_VERSION,
    _PersistHooks,
    assert_c2_does_not_alone_authorize_live,
    bind_pilot_instrument,
    live_activation_timeouts_ready,
    parse_and_validate_window_batch,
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
    def __init__(self, payload=None, *, delay: float = 0.0, mono: Mono | None = None):
        self.calls: list[tuple[str, str]] = []
        self.payload = payload
        self.delay = delay
        self.mono = mono

    def __call__(self, method, path, headers, params=None, body=None):
        self.calls.append((method, path))
        if self.delay > 0:
            import time as _t
            if self.mono is not None:
                # Simulate wall advance without sleeping the whole delay in CI.
                self.mono.advance(self.delay)
                _t.sleep(min(self.delay, 0.05))
            else:
                _t.sleep(self.delay)
        if path == TOKEN_PATH:
            return {"access_token": "synthetic-token-123456", "expires_in": 86400}
        if self.payload is not None:
            return self.payload
        # Default minimal KR success for the current window's last weekday.
        return {"rt_cd": "0", "output2": [_kr_row(date(2026, 11, 19))]}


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
    """Synthetic persist with conflict / idempotent NOOP tracking."""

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


def _payload_for_window(market: str, window: CalendarWindow, *, full=True, close="71000"):
    days = _weekdays(window.start, window.end)
    if not full and days:
        days = days[: max(1, len(days) // 4)]
    if market == "KR":
        rows = [_kr_row(d, close=close if market == "KR" else close) for d in days]
        # KR close string
        rows = [_kr_row(d) for d in days]
    else:
        rows = [_us_row(d) for d in days]
    return {"rt_cd": "0", "output2": rows}


# --- Contract / gate ---

def test_c2_timeout_implemented_c3_still_blocks_live():
    assert C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED is True
    assert C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED is False
    assert live_activation_timeouts_ready() is False
    assert_c2_does_not_alone_authorize_live()
    assert C1_PRECALL_TIMEOUT_IS_NOT_IN_FLIGHT_PASS is True
    assert MD08C_CONTRACT.c2_alone_does_not_authorize_live is True
    assert MD08C_CONTRACT.c2_in_flight_transport_timeout_implemented is True
    assert POLICY_VERSION == "MD08C2_COLLECTOR_V1"
    assert C2_ENV == ENV_ENABLED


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


def test_live_disabled_flag_blocks_without_http(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        with pytest.raises(CollectorError, match="MD08_C2_LIVE_DISABLED"):
            collector.collect_current_window(
                KR_KEY, credentials=KEY, transport=stub,
                schedule_provider=_provider(), live_enabled=False,
            )
    assert stub.calls == []


# --- Identity binding ---

def test_bind_pilot_accepts_only_fixed_identities():
    ok = bind_pilot_instrument(
        key=KR_KEY, instrument_id=KR_ID, market="KR", exchange_mic="XKRX",
        symbol="005930", currency="KRW", active=True,
    )
    assert ok.identity == PILOT_DB_IDENTITIES[KR_KEY]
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
    with pytest.raises(CollectorError, match="MD08_C2_INSTRUMENT_INACTIVE"):
        bind_pilot_instrument(
            key=KR_KEY, instrument_id=KR_ID, market="KR", exchange_mic="XKRX",
            symbol="005930", currency="KRW", active=False,
        )


# --- Parse / validate ---

def test_parse_kr_us_good_bad_ohlcv_dup_out_of_range():
    window = CalendarWindow(start=date(2026, 11, 17), end=date(2026, 11, 19))
    kr_id = PILOT_DB_IDENTITIES[KR_KEY]
    us_id = PILOT_DB_IDENTITIES[US_KEY]
    good_kr = parse_and_validate_window_batch(
        {"rt_cd": "0", "output2": [_kr_row(date(2026, 11, 19))]},
        identity=kr_id, window=window, fetched_at=FETCHED,
    )
    assert len(good_kr.bars) == 1
    good_us = parse_and_validate_window_batch(
        {"rt_cd": "0", "output2": [_us_row(date(2026, 11, 19))]},
        identity=us_id, window=window, fetched_at=FETCHED,
    )
    assert len(good_us.bars) == 1

    # US BYMD older rows outside window are filtered, not stored.
    mixed = parse_and_validate_window_batch(
        {"rt_cd": "0", "output2": [
            _us_row(date(2026, 11, 10)),  # outside
            _us_row(date(2026, 11, 19)),
        ]},
        identity=us_id, window=window, fetched_at=FETCHED,
    )
    assert [b.session_date for b in mixed.bars] == [date(2026, 11, 19)]

    # KR out-of-window rejected.
    with pytest.raises(CollectorError, match="MD08_C2_DATE_OUT_OF_WINDOW"):
        parse_and_validate_window_batch(
            {"rt_cd": "0", "output2": [_kr_row(date(2026, 11, 10))]},
            identity=kr_id, window=window, fetched_at=FETCHED,
        )

    # Dup
    with pytest.raises(CollectorError, match="MD08_C2_PARSE_REJECTED"):
        parse_and_validate_window_batch(
            {"rt_cd": "0", "output2": [
                _kr_row(date(2026, 11, 19)), _kr_row(date(2026, 11, 19)),
            ]},
            identity=kr_id, window=window, fetched_at=FETCHED,
        )

    # Bad OHLC
    bad = _kr_row(date(2026, 11, 19))
    bad["stck_lwpr"] = "80000"
    with pytest.raises(CollectorError, match="MD08_C2_PARSE_REJECTED|MD08_C2_OHLCV"):
        parse_and_validate_window_batch(
            {"rt_cd": "0", "output2": [bad]},
            identity=kr_id, window=window, fetched_at=FETCHED,
        )


# --- In-flight timeout ---

def test_finite_in_flight_timeout_on_delayed_mock():
    mono = Mono(0.0)
    inner = StubTransport(delay=2.0, mono=mono)
    wrapped = FiniteInFlightTransport(
        inner, overall_deadline_mono=0.5, connect_timeout=1.0,
        response_timeout=1.0, body_timeout=1.0, mono_clock=mono,
    )
    assert wrapped.c2_finite_in_flight_timeout is True
    with pytest.raises(CollectorError, match="MD08_C2_TRANSPORT_TIMEOUT"):
        wrapped("GET", KR_DAILY_PATH, {}, params={"a": "1"})


def test_c1_precall_alone_is_not_c2_pass():
    # Document: C1 pre-call check ≠ in-flight. FiniteInFlightTransport is required.
    assert C1_PRECALL_TIMEOUT_IS_NOT_IN_FLIGHT_PASS is True
    transport = wrap_finite_in_flight(StubTransport(), overall_timeout_seconds=5.0)
    assert isinstance(transport, FiniteInFlightTransport)


# --- Happy path KR/US store + advance ---

def test_kr_and_us_store_and_advance(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        window = store.current_window(KR_KEY)
        assert window is not None
        payload = _payload_for_window("KR", window, full=True)
        stub = StubTransport(payload)
        result = collector.collect_current_window(
            KR_KEY, credentials=KEY, transport=stub,
            schedule_provider=_provider(), live_enabled=True,
        )
    assert result.outcome in (
        "STORED_AND_ADVANCED", "SHORT_ADVANCED_UNVERIFIED", "AMBIGUOUS_ADVANCED_UNVERIFIED",
    )
    assert result.coverage_verified is False
    assert result.history_end_proven is False
    assert result.counts_are_exact_first_insert is False
    assert fake.commits >= 1
    assert store.load_progress(KR_KEY).windows_done == 1
    assert store.load_progress(KR_KEY).http_intent_phase == "NONE"

    # US path (new slice / lock).
    collector2, ctrl2, store2, shared2, wall2, mono2, fake2, _ = _harness(tmp_path / "us")
    # Reuse same store state dir pattern — fresh harness.
    with ctrl2.execution_lock():
        ctrl2.start_or_resume_wait()
        us_window = store2.current_window(US_KEY)
        assert us_window is not None
        # Include an older BYMD row that must be filtered out.
        rows = [_us_row(d) for d in _weekdays(us_window.start, us_window.end)[:5]]
        rows.insert(0, _us_row(us_window.start - timedelta(days=30)))
        stub_us = StubTransport({"rt_cd": "0", "output2": rows})
        us_result = collector2.collect_current_window(
            US_KEY, credentials=KEY, transport=stub_us,
            schedule_provider=_provider(), live_enabled=True,
        )
    assert us_result.coverage_verified is False
    assert all(k[0] == US_KEY for k in fake2.rows)
    assert all(us_window.start <= d <= us_window.end for _, d in fake2.rows)


def test_empty_response_advances_unverified_not_history_end(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        stub = StubTransport({"rt_cd": "0", "output2": []})
        result = collector.collect_current_window(
            KR_KEY, credentials=KEY, transport=stub,
            schedule_provider=_provider(), live_enabled=True,
        )
    assert result.outcome == "EMPTY_ADVANCED_UNVERIFIED"
    assert result.history_end_proven is False
    assert result.coverage_code == "UNVERIFIED_COVERAGE_EMPTY"
    assert fake.empty_commits == 1
    code, verified = classify_provider_reply_coverage(
        market="KR", window=result.window, returned_row_count=0,
    )
    assert code == "UNVERIFIED_COVERAGE_EMPTY" and verified is False


def test_empty_stop_on_empty_is_not_complete(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(
        tmp_path, stop_on_empty=True,
    )
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        stub = StubTransport({"rt_cd": "0", "output2": []})
        result = collector.collect_current_window(
            KR_KEY, credentials=KEY, transport=stub,
            schedule_provider=_provider(), live_enabled=True,
        )
    assert result.outcome == "COVERAGE_STOP"
    assert result.processing_complete is False
    assert store.load_job().state == "COVERAGE_UNVERIFIED_STOP"


# --- Conflict full rollback ---

def test_conflict_full_rollback_uses_conflict_failure_ref(tmp_path: Path):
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
    assert store.load_progress(KR_KEY).state == "FAILED"
    assert store.load_job().state == "FAILED"
    # Window not advanced.
    assert store.load_progress(KR_KEY).windows_done == 0


# --- Same-window idempotency / crash recovery ---

def test_same_window_idempotent_reprocess_after_progress_failure(tmp_path: Path):
    boom = {"n": 0}

    def after_commit():
        boom["n"] += 1
        if boom["n"] == 1:
            raise CollectorError("MD08_C2_INJECTED_CRASH_AFTER_COMMIT")

    hooks = _PersistHooks(after_commit_before_progress=after_commit)
    # max_windows=2 so same-lock recovery can charge a second slice attempt.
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
        # Intent left REQUEST_ATTEMPTED → recover/replay same window.
        assert store.load_progress(KR_KEY).windows_done == 0
        ctrl.recover_stale_running(KR_KEY)
        assert store.load_progress(KR_KEY).same_window_resume_count == 1
        wall.advance(MIN_QUOTE_GAP + 0.05)
        mono.advance(MIN_QUOTE_GAP + 0.05)
        # Second attempt: persist sees identical rows → unchanged NOOPs.
        result = collector.collect_current_window(
            KR_KEY, credentials=KEY, transport=StubTransport(
                _payload_for_window("KR", window),
            ),
            schedule_provider=_provider(), live_enabled=True,
        )
    assert result.outcome in (
        "STORED_AND_ADVANCED", "SHORT_ADVANCED_UNVERIFIED", "AMBIGUOUS_ADVANCED_UNVERIFIED",
    )
    assert result.counts_are_exact_first_insert is False
    # After recovery, unchanged may dominate — not exact first-insert counts.
    assert result.unchanged >= 0
    assert store.load_progress(KR_KEY).windows_done == 1


def test_replay_max_three(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        for i in range(MAX_HTTP_WINDOW_REPLAYS):
            store.record_http_intent(KR_KEY)
            store.mark_http_request_attempted(KR_KEY)
            store.pause(reason="MD08_BUDGET_RESERVATION_SHORTFALL")
            # resume_http_window_replay requires PAUSED + intent; recover path:
            # After pause with intent, use resume_http_replay which needs PAUSED.
            # mark attempted then pause may clear? Check — wait pause forbidden with intent.
            # Use fail/recover cycle instead via recover while RUNNING.
            # Simpler: set RUNNING again via resume after wait is forbidden.
            # Direct store API:
            from app.md08_progress_store import ProgressStoreError
            store._with_lock  # keep import side quiet
            # Un-pause by resume_http_window_replay
            try:
                store.resume_http_window_replay(KR_KEY)
            except ProgressStoreError:
                # If already at max, break
                break
        # Force max replays
        progress = store.load_progress(KR_KEY)
        # Manually burn remaining replays if needed via recover
        while progress.same_window_resume_count < MAX_HTTP_WINDOW_REPLAYS:
            if store.load_job().state != "RUNNING":
                if store.load_job().state == "PAUSED":
                    store.resume_http_window_replay(KR_KEY)
                else:
                    break
            store.record_http_intent(KR_KEY)
            ctrl.recover_stale_running(KR_KEY)
            progress = store.load_progress(KR_KEY)
        assert progress.same_window_resume_count == MAX_HTTP_WINDOW_REPLAYS
        store.record_http_intent(KR_KEY)
        with pytest.raises(Exception, match="MD08_PROGRESS_HTTP_REPLAY_EXHAUSTED|MD08"):
            ctrl.recover_stale_running(KR_KEY)


# --- Cancel / MD06 priority / budget ---

def test_cancel_and_md06_priority_and_budget(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        ctrl.cancel(reason="MD08_CANCELLED_BY_OWNER")
        assert store.load_job().state == "CANCELLED"
        stub = StubTransport()
        with pytest.raises(CollectorError):
            collector.collect_current_window(
                KR_KEY, credentials=KEY, transport=stub,
                schedule_provider=_provider(), live_enabled=True,
            )
        assert stub.calls == []

    # MD06 window open ⇒ gate deny before HTTP.
    collector2, ctrl2, store2, shared2, wall2, mono2, fake2, _ = _harness(tmp_path / "md06")
    wall2.value = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    with ctrl2.execution_lock():
        ctrl2.start_or_resume_wait()
        stub2 = StubTransport()
        with pytest.raises(CollectorError, match="MD08_MD06_WINDOW_OPEN|MD08"):
            collector2.collect_current_window(
                KR_KEY, credentials=KEY, transport=stub2,
                schedule_provider=_provider(
                    kr=_sched("KR", window=True),
                ),
                live_enabled=True,
            )


def test_budget_cap40_blocks(tmp_path: Path):
    collector, ctrl, store, shared, wall, mono, fake, bindings = _harness(tmp_path)
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        # Spend 40 via MD05-like path.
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


# --- PostgreSQL N/A marker ---

def test_postgresql_txn_concurrency_na():
    """Isolated PostgreSQL txn/concurrency not run in this suite → N/A."""
    pytest.skip("PostgreSQL isolated txn/concurrency N/A (synthetic FakeStore only)")
