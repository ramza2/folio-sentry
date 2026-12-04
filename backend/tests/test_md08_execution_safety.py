"""MD08C1 execution-safety synthetic tests. No live KIS/ops/DB."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from zoneinfo import ZoneInfo

import pytest

from app.kis_readonly import KR_DAILY_PATH, TOKEN_PATH, KisCredentials
from app.kis_shared_state import KisSharedState, MIN_QUOTE_GAP, MIN_TOKEN_ISSUE_GAP
from app.md08_execution_safety import (
    ENV_ENABLED,
    MD06_HEADROOM_SECONDS,
    ExecutionSafetyError,
    Md08ExecutionSafetyController,
    POLICY_VERSION,
    acquire_md06_collector_lock,
    bind_raw_daily_request,
    is_md08_execution_enabled,
    observe_md06_schedule,
)
from app.md08_long_history_planner import (
    AUTO_REQUEST_CAP,
    MANUAL_REQUEST_CAP,
    MD08C_CONTRACT,
    CalendarWindow,
    Md06ScheduleInput,
    PilotApproval,
    plan_instrument,
)
from app.md08_progress_store import (
    MAX_HTTP_WINDOW_REPLAYS,
    STATE_FILE,
    STORE_POLICY_VERSION,
    Md08ProgressStore,
    ProgressStoreError,
    instrument_key,
)

APPROVAL = PilotApproval(
    scope="PILOT_1Y_005930_AAPL",
    approval_id="owner-pilot-1y-001",
    approved_depth="1Y",
    approved_instruments=(("KR", "005930"), ("US", "AAPL")),
)
KEY = KisCredentials("synthetic-appkey", "synthetic-appsecret")
KR_KEY = instrument_key("KR", "005930")
US_KEY = instrument_key("US", "AAPL")
QUIET = datetime(2026, 12, 1, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))  # Tue 00:00 KST


class Clock:
    def __init__(self, value: datetime):
        self.value = value

    def __call__(self):
        return self.value

    def set(self, value: datetime):
        self.value = value

    def advance(self, seconds: float):
        self.value = self.value + timedelta(seconds=seconds)


class StubTransport:
    def __init__(self, *, fail_quote: bool = False, fail_token: bool = False):
        self.calls: list[tuple[str, str]] = []
        self.fail_quote = fail_quote
        self.fail_token = fail_token

    def __call__(self, method, path, headers, params=None, body=None):
        self.calls.append((method, path))
        if path == TOKEN_PATH:
            if self.fail_token:
                raise RuntimeError("PRIVATE synthetic token error")
            return {"access_token": "synthetic-token-123456", "expires_in": 86400}
        if self.fail_quote:
            raise RuntimeError("PRIVATE synthetic quote error")
        return {
            "rt_cd": "0",
            "output2": [{
                "stck_bsop_date": "20261119", "stck_oprc": "70000", "stck_hgpr": "72000",
                "stck_lwpr": "69000", "stck_clpr": "71000", "acml_vol": "1",
            }],
        }


def _plans(end: date = date(2026, 12, 1)):
    return (
        plan_instrument("KR", "005930", target_end=end, depth="1Y", approval=APPROVAL),
        plan_instrument("US", "AAPL", target_end=end, depth="1Y", approval=APPROVAL),
    )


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
    kr = kr or _sched("KR")
    us = us or _sched("US")
    return lambda: (kr, us)


def _private_dirs(tmp_path: Path):
    md06 = tmp_path / "md06"
    md08 = tmp_path / "md08"
    md06.mkdir(parents=True, mode=0o700)
    md08.mkdir(parents=True, mode=0o700)
    return md06, md08


def _controller(tmp_path: Path, *, enabled=True, allow_token=True, clock=None,
                request_cap=AUTO_REQUEST_CAP, lock_timeout=2.0, max_windows=1,
                slice_wall=30.0):
    md06, md08 = _private_dirs(tmp_path)
    wall = clock or Clock(QUIET)
    shared = KisSharedState(md06, clock=lambda: wall().timestamp(), request_cap=request_cap)
    store = Md08ProgressStore(md08, clock=wall)
    store.create_job(approval=APPROVAL, plans=_plans())
    ctrl = Md08ExecutionSafetyController(
        md06_state_dir=md06,
        progress_store=store,
        shared_state=shared,
        enabled=enabled,
        allow_new_token=allow_token,
        approval=APPROVAL,
        clock=wall,
        lock_timeout_seconds=lock_timeout,
        request_cap=request_cap,
        max_windows_per_slice=max_windows,
        slice_wall_seconds=slice_wall,
        sleeper=lambda _s: None,
    )
    return ctrl, store, shared, md06, wall


def test_default_off_zero_outbound(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(ENV_ENABLED, raising=False)
    assert is_md08_execution_enabled() is False
    ctrl, store, shared, md06, wall = _controller(tmp_path, enabled=False)
    stub = StubTransport()
    with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_DISABLED"):
        with ctrl.execution_lock():
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=stub,
                exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=True,
            )
    assert stub.calls == []
    assert STORE_POLICY_VERSION == "MD08C1_PROGRESS_V1"
    assert POLICY_VERSION == "MD08C1_EXEC_SAFETY_V1"
    assert MD08C_CONTRACT.execution_safety_controller_default_off is True


def test_dual_market_dst_unclear_and_headroom(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    wall.set(datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")))
    gate = ctrl.revalidate_dual_market(
        md06_kr=_sched("KR"), md06_us=_sched("US"),
        used_requests_24h=0, token_usable_cached=True, token_may_need_new_issue=False,
    )
    assert gate.allowed is False and gate.reason_code == "MD08_MD06_WINDOW_OPEN"

    wall.set(datetime(2026, 3, 10, 7, 0, tzinfo=ZoneInfo("America/New_York")))
    assert observe_md06_schedule(
        "US", wall(), timer_active=False, collector_lock_held=False, active_target_count=1,
    ).in_collection_window is True

    wall.set(QUIET)
    unclear = ctrl.revalidate_dual_market(
        md06_kr=_sched("KR", clarity="UNCLEAR"), md06_us=_sched("US"),
        used_requests_24h=0, token_usable_cached=True, token_may_need_new_issue=False,
    )
    assert unclear.allowed is False and unclear.reason_code == "MD08_MD06_SCHEDULE_UNCLEAR"

    # Timer fire within headroom ⇒ deny.
    soon = QUIET + timedelta(seconds=MD06_HEADROOM_SECONDS - 10)
    tight = ctrl.revalidate_dual_market(
        md06_kr=_sched("KR", fire=soon), md06_us=_sched("US"),
        used_requests_24h=0, token_usable_cached=True, token_may_need_new_issue=False,
    )
    assert tight.allowed is False and tight.reason_code == "MD08_MD06_HEADROOM_INSUFFICIENT"


def test_lock_owner_mismatch_and_shared_path(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        started = Event()
        result: list[str] = []

        def other():
            try:
                ctrl.start_or_resume_wait()
            except ExecutionSafetyError as exc:
                result.append(str(exc))
            started.set()

        t = Thread(target=other)
        t.start()
        assert started.wait(1.0)
        t.join(1.0)
        assert result == ["MD08_EXEC_LOCK_OWNER_MISMATCH"]

    other_dir = tmp_path / "other"
    other_dir.mkdir(mode=0o700)
    other_shared = KisSharedState(other_dir, clock=lambda: wall().timestamp())
    with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_SHARED_PATH_MISMATCH"):
        Md08ExecutionSafetyController(
            md06_state_dir=md06, progress_store=store, shared_state=other_shared,
            enabled=True, approval=APPROVAL, clock=wall,
        )


def test_md05_concurrency_after_advisory_preflight(tmp_path: Path):
    """Advisory preflight must not authorize spend; MD05 can consume before gate."""
    ctrl, store, shared, md06, wall = _controller(
        tmp_path, request_cap=AUTO_REQUEST_CAP, slice_wall=600.0,
    )
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        # Issue token + one quote via MD05-like call_quote (no critical gate).
        shared.call_quote(
            KEY, stub, path=KR_DAILY_PATH, tr_id="FHKST03010100",
            params={"a": "1"}, live_enabled=True, allow_new_token=True,
        )
        # Token+quote used 2. Fill to 40 under shared/auto cap.
        for i in range(38):
            wall.advance(MIN_QUOTE_GAP + 0.01)
            shared.call_quote(
                KEY, stub, path=KR_DAILY_PATH, tr_id="FHKST03010100",
                params={"a": str(i)}, live_enabled=True, allow_new_token=False,
            )
        advisory = ctrl.advisory_preflight(KEY)
        assert advisory.advisory_only is True
        assert advisory.used_requests_24h == 40
        # Concurrent MD05 already spent; authoritative gate must deny.
        wall.advance(MIN_QUOTE_GAP + 0.01)
        with pytest.raises(ExecutionSafetyError, match="MD08_USED_AT_OR_ABOVE_SPEND_CAP|MD08_BUDGET"):
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=StubTransport(),
                exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=True,
            )


def test_in_lock_gate_blocks_md05_spend_race(tmp_path: Path):
    """critical_gate re-checks under flock; MD05 cannot sneak a debit between."""
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    stub = StubTransport()
    spent = Event()
    proceed = Event()

    class RacingTransport(StubTransport):
        def __call__(self, method, path, headers, params=None, body=None):
            # First HTTP from MD08 (token or quote) — inject MD05 spend attempt.
            # MD05 cannot take KIS lock while MD08 holds it; BlockingIOError expected.
            if not spent.is_set():
                spent.set()

                def md05():
                    try:
                        shared.call_quote(
                            KEY, StubTransport(), path=KR_DAILY_PATH, tr_id="FHKST03010100",
                            params={"race": "1"}, live_enabled=True, allow_new_token=True,
                        )
                    except Exception as exc:
                        proceed.err = str(exc)  # type: ignore[attr-defined]
                    proceed.set()

                Thread(target=md05).start()
                # Give the racer a moment to hit LOCK_BUSY while we hold flock.
                import time as _t
                _t.sleep(0.05)
            return super().__call__(method, path, headers, params=params, body=body)

    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        result = ctrl.authorized_http_get(
            key=KR_KEY, credentials=KEY, transport=RacingTransport(),
            exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=True,
        )
    assert result["rt_cd"] == "0"
    assert proceed.wait(1.0)
    assert "KIS_SHARED_LOCK_BUSY" in getattr(proceed, "err", "")
    assert store.load_progress(KR_KEY).http_intent_phase == "REQUEST_ATTEMPTED"


def test_intent_recorded_cannot_clear_or_wait_pause(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        store.record_http_intent(KR_KEY)
        with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_HTTP_INTENT_CLEAR_FORBIDDEN"):
            store.clear_http_intent(KR_KEY)
        with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_WAIT_WHILE_HTTP_INTENT_FORBIDDEN"):
            ctrl.pause_wait(reason="MD08_BUDGET_RESERVATION_SHORTFALL")
        # Crash path: recover burns replay (intent present).
        ctrl.recover_stale_running(KR_KEY)
    assert store.load_progress(KR_KEY).same_window_resume_count == 1
    assert store.load_progress(US_KEY).same_window_resume_count == 0


def test_abort_intent_only_before_http_same_attempt(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        # Abort only for intents recorded under this process hold_lock (invocation).
        with store.hold_lock():
            store.record_http_intent(KR_KEY)
            attempt = store.current_attempt_id(KR_KEY)
            store.abort_intent_before_http(KR_KEY, attempt_id=attempt)
        assert store.load_progress(KR_KEY).http_intent_phase == "NONE"
        with store.hold_lock():
            store.record_http_intent(KR_KEY)
            store.mark_http_request_attempted(KR_KEY)
            with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_HTTP_INTENT"):
                store.abort_intent_before_http(
                    KR_KEY, attempt_id=store.current_attempt_id(KR_KEY),
                )


def test_crash_intent_abort_forbidden_and_reentry_blocked(tmp_path: Path):
    """Leftover crash intent cannot be aborted; external re-call must recover."""
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        # Simulate crash leftover: durable intent without process abort allowance.
        store.record_http_intent(KR_KEY)
        attempt = store.current_attempt_id(KR_KEY)
        with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_HTTP_INTENT_ABORT_FORBIDDEN"):
            store.abort_intent_before_http(KR_KEY, attempt_id=attempt)
        with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_ACTIVE_INTENT_REQUIRES_RECOVERY"):
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=StubTransport(),
                exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=True,
            )
        # Recovery burns replay and mints a new attempt id.
        before = store.load_progress(KR_KEY).same_window_resume_count
        ctrl.recover_stale_running(KR_KEY)
        assert store.load_progress(KR_KEY).http_intent_phase == "NONE"
        assert store.load_progress(KR_KEY).same_window_resume_count == before + 1


def test_no_intent_running_recovery_without_replay_burn(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        before_kr = store.load_progress(KR_KEY)
        before_us = store.load_progress(US_KEY)
        assert before_kr.http_intent_phase == "NONE"
        ctrl.recover_stale_running(KR_KEY)
        after_kr = store.load_progress(KR_KEY)
        after_us = store.load_progress(US_KEY)
        assert after_kr.same_window_resume_count == 0
        assert after_us.same_window_resume_count == 0
        assert after_kr.current_attempt_id != before_kr.current_attempt_id
        assert after_us.current_attempt_id != before_us.current_attempt_id


def test_progress_store_hold_lock_thread_ownership(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        started = Event()
        err: list[str] = []

        def other():
            try:
                store.record_http_intent(KR_KEY)
            except ProgressStoreError as exc:
                err.append(str(exc))
            started.set()

        with store.hold_lock():
            t = Thread(target=other)
            t.start()
            assert started.wait(1.0)
            t.join(1.0)
        assert err == ["MD08_PROGRESS_LOCK_OWNER_MISMATCH"]


def test_failed_http_charges_slice_and_blocks_retry(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path, max_windows=1, slice_wall=600.0)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        with pytest.raises(
            ExecutionSafetyError,
            match="MD08_EXEC_TRANSPORT_FAILED|KIS_SHARED_QUOTE_REQUEST_FAILED",
        ):
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=StubTransport(fail_quote=True),
                exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=True,
            )
        assert store.load_progress(KR_KEY).http_intent_phase == "REQUEST_ATTEMPTED"
        # Must recover before any retry.
        ctrl.recover_stale_running(KR_KEY)
        wall.advance(MIN_QUOTE_GAP + 0.01)
        with pytest.raises(ExecutionSafetyError, match="MD08_SLICE_BUDGET_EXHAUSTED"):
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=StubTransport(),
                exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=True,
            )


def test_critical_gate_rechecks_monotonic_deadline(tmp_path: Path):
    class Mono:
        def __init__(self, value: float = 1000.0):
            self.value = value

        def __call__(self) -> float:
            return self.value

        def advance(self, seconds: float) -> None:
            self.value += seconds

    mono = Mono()
    md06, md08 = _private_dirs(tmp_path)
    wall = Clock(QUIET)
    shared = KisSharedState(md06, clock=lambda: wall().timestamp())
    store = Md08ProgressStore(md08, clock=wall)
    store.create_job(approval=APPROVAL, plans=_plans())
    ctrl = Md08ExecutionSafetyController(
        md06_state_dir=md06,
        progress_store=store,
        shared_state=shared,
        enabled=True,
        allow_new_token=True,
        approval=APPROVAL,
        clock=wall,
        mono_clock=mono,
        max_windows_per_slice=2,
        slice_wall_seconds=5.0,
        sleeper=lambda _s: None,
    )
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        mono.advance(6.0)
        with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_SLICE_DEADLINE"):
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=StubTransport(),
                exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=True,
            )


def test_peer_replay_isolation_and_legacy_none_bypass_blocked(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        store.record_http_intent(KR_KEY)
        store.mark_http_request_attempted(KR_KEY)
        store.pause(reason="MD08_HTTP_ATTEMPT_INTERRUPTED")
        # key=None without any intent would fail; with KR intent only KR burns.
        store.resume_http_window_replay(None)
        assert store.load_progress(KR_KEY).same_window_resume_count == 1
        assert store.load_progress(US_KEY).same_window_resume_count == 0
        # Legacy burn-all without intent is blocked.
        store.pause(reason="MD08_PAUSED")
        with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_HTTP_INTENT_REQUIRED"):
            store.resume_http_window_replay(None)


def test_http_replay_max3_peer_untouched(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        while store.load_progress(KR_KEY).same_window_resume_count < MAX_HTTP_WINDOW_REPLAYS:
            store.record_http_intent(KR_KEY)
            store.mark_http_request_attempted(KR_KEY)
            store.pause(reason="MD08_HTTP_ATTEMPT_INTERRUPTED")
            ctrl.resume_http_replay(KR_KEY)
        store.record_http_intent(KR_KEY)
        store.mark_http_request_attempted(KR_KEY)
        store.pause(reason="MD08_HTTP_ATTEMPT_INTERRUPTED")
        with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_RESUME_LIMIT"):
            ctrl.resume_http_replay(KR_KEY)
    assert store.load_progress(US_KEY).same_window_resume_count == 0


def test_bounded_slice_one_window_and_deadline(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path, max_windows=1, slice_wall=60.0)
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        ctrl.authorized_http_get(
            key=KR_KEY, credentials=KEY, transport=stub,
            exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=True,
        )
        wall.advance(MIN_QUOTE_GAP + 0.01)
        with pytest.raises(ExecutionSafetyError, match="MD08_SLICE_BUDGET_EXHAUSTED"):
            ctrl.authorized_http_get(
                key=US_KEY, credentials=KEY, transport=StubTransport(),
                exchange_mic="XNAS", schedule_provider=_provider(), live_enabled=True,
            )
    # Separate lock: wall-clock deadline enforcement.
    ctrl2, store2, shared2, md062, wall2 = _controller(
        tmp_path / "deadline", max_windows=2, slice_wall=1.0,
    )
    with ctrl2.execution_lock():
        ctrl2.start_or_resume_wait()
        wall2.advance(2.0)
        with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_SLICE_DEADLINE"):
            ctrl2.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=StubTransport(),
                exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=True,
            )


def test_bind_rejects_arbitrary_and_wrong_symbol(tmp_path: Path):
    window = CalendarWindow(date(2026, 1, 1), date(2026, 1, 31))
    bound = bind_raw_daily_request(key=KR_KEY, exchange_mic="XKRX", window=window)
    assert bound.path == KR_DAILY_PATH
    assert bound.params["FID_ORG_ADJ_PRC"] == "1"
    assert bound.price_basis == "RAW"
    with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_C2_EXCHANGE_IDENTITY_REQUIRED"):
        bind_raw_daily_request(key=US_KEY, exchange_mic="", window=window)


def test_authorized_http_success_and_live_disabled(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_LIVE_DISABLED"):
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=stub,
                exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=False,
            )
        assert stub.calls == []
        result = ctrl.authorized_http_get(
            key=KR_KEY, credentials=KEY, transport=stub,
            exchange_mic="XKRX", schedule_provider=_provider(), live_enabled=True,
        )
    assert result["rt_cd"] == "0"
    assert store.load_progress(KR_KEY).http_intent_phase == "REQUEST_ATTEMPTED"
    assert list(md06.glob("md06-*-*.attempted")) == []
    import json
    data = json.loads((tmp_path / "md08" / STATE_FILE).read_text(encoding="utf-8"))
    assert data["schema"] == "MD08C1_PROGRESS_V1"


def test_cap40_manual60_reserve_and_token_default_deny(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path, request_cap=MANUAL_REQUEST_CAP)
    fire = QUIET + timedelta(hours=20)
    gate = ctrl.revalidate_dual_market(
        md06_kr=_sched("KR", targets=2, fire=fire),
        md06_us=_sched("US", targets=2, fire=fire),
        used_requests_24h=39,
        token_usable_cached=True,
        token_may_need_new_issue=False,
    )
    assert gate.allowed is False
    assert gate.budget is not None and gate.budget.effective_cap == 40

    denied = Md08ExecutionSafetyController(
        md06_state_dir=md06, progress_store=store, shared_state=shared,
        enabled=True, allow_new_token=False, approval=APPROVAL, clock=wall,
        sleeper=lambda _s: None,
    )
    token_gate = denied.revalidate_dual_market(
        md06_kr=_sched("KR"), md06_us=_sched("US"),
        used_requests_24h=0, token_usable_cached=False, token_may_need_new_issue=True,
    )
    assert token_gate.reason_code == "MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED"


def test_approval_mismatch_and_cancel(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        ctrl.cancel()
    assert store.load_job().state == "CANCELLED"
    other = PilotApproval(
        scope="PILOT_1Y_005930_AAPL",
        approval_id="owner-pilot-1y-999",
        approved_depth="1Y",
        approved_instruments=(("KR", "005930"), ("US", "AAPL")),
    )
    md062, md082 = _private_dirs(tmp_path / "mismatch")
    wall2 = Clock(QUIET)
    shared2 = KisSharedState(md062, clock=lambda: wall2().timestamp())
    store2 = Md08ProgressStore(md082, clock=wall2)
    store2.create_job(approval=APPROVAL, plans=_plans())
    bad = Md08ExecutionSafetyController(
        md06_state_dir=md062, progress_store=store2, shared_state=shared2,
        enabled=True, allow_new_token=True, approval=other, clock=wall2,
        sleeper=lambda _s: None,
    )
    with bad.execution_lock():
        with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_APPROVAL_MISMATCH"):
            bad.start_or_resume_wait()


def test_schedule_provider_missing_fail_closed(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_SCHEDULE"):
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=stub,
                exchange_mic="XKRX",
                schedule_provider=lambda: None,  # type: ignore[arg-type,return-value]
                live_enabled=True,
            )


@pytest.mark.parametrize("blocked_debit,expected_calls,error_code", [
    (1, [], "KIS_SHARED_TOKEN_REQUEST_FAILED"),
    (2, [("POST", TOKEN_PATH)], "KIS_SHARED_QUOTE_REQUEST_FAILED"),
])
def test_c5c_priority_change_after_durable_debit_before_transport(
    tmp_path, monkeypatch, blocked_debit, expected_calls, error_code,
):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    stub = StubTransport()
    original_reserve = shared._reserve
    debits = []

    def reserve(state, now):
        original_reserve(state, now)
        debits.append(now)

    def schedules():
        if len(debits) >= blocked_debit:
            return _sched("KR", timer=True), _sched("US")
        return _provider()()

    monkeypatch.setattr(shared, "_reserve", reserve)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        with pytest.raises(ExecutionSafetyError, match=error_code):
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=stub,
                exchange_mic="XKRX", schedule_provider=schedules, live_enabled=True,
            )
        assert stub.calls == expected_calls
        assert len(debits) == blocked_debit
        assert store.load_progress(KR_KEY).http_intent_phase == "REQUEST_ATTEMPTED"
        # The reserved-but-blocked request is conservatively retained. No
        # automatic retry or unsafe intent clearing after durable reservation.
        assert ctrl.advisory_preflight(KEY).used_requests_24h == blocked_debit
