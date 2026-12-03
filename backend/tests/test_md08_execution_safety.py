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
    ExecutionSafetyError,
    MD06_COLLECTOR_LOCK,
    Md08ExecutionSafetyController,
    POLICY_VERSION,
    acquire_md06_collector_lock,
    is_md08_execution_enabled,
    observe_md06_schedule,
)
from app.md08_long_history_planner import (
    AUTO_REQUEST_CAP,
    MANUAL_REQUEST_CAP,
    MD08C_CONTRACT,
    Md06ScheduleInput,
    PilotApproval,
    plan_instrument,
)
from app.md08_progress_store import (
    MAX_HTTP_WINDOW_REPLAYS,
    STATE_FILE,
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
# Quiet wall-clock outside both MD06 Tue–Sat 06–12 windows.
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
    def __init__(self, *, fail_quote: bool = False):
        self.calls: list[tuple[str, str]] = []
        self.fail_quote = fail_quote

    def __call__(self, method, path, headers, params=None, body=None):
        self.calls.append((method, path))
        if path == TOKEN_PATH:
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


def _private_dirs(tmp_path: Path):
    md06 = tmp_path / "md06"
    md08 = tmp_path / "md08"
    md06.mkdir(parents=True, mode=0o700)
    md08.mkdir(parents=True, mode=0o700)
    return md06, md08


def _controller(tmp_path: Path, *, enabled=True, allow_token=True, clock=None,
                request_cap=AUTO_REQUEST_CAP, lock_timeout=2.0):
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
        sleeper=lambda _s: None,
    )
    return ctrl, store, shared, md06, wall


def test_default_off_zero_outbound_and_env_gate(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(ENV_ENABLED, raising=False)
    assert is_md08_execution_enabled() is False
    ctrl, store, shared, md06, wall = _controller(tmp_path, enabled=False, allow_token=True)
    stub = StubTransport()
    with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_DISABLED"):
        with ctrl.execution_lock():
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=stub,
                path=KR_DAILY_PATH, tr_id="FHKST03010100",
                params={"FID_INPUT_DATE_1": "20260101", "FID_INPUT_DATE_2": "20260131"},
                md06_kr=_sched("KR"), md06_us=_sched("US"), live_enabled=True,
            )
    assert stub.calls == []
    assert MD08C_CONTRACT.execution_safety_controller_default_off is True
    assert MD08C_CONTRACT.collector_cli_wiring_deferred_to_c2_c3 is True
    assert POLICY_VERSION == "MD08C1_EXEC_SAFETY_V1"


def test_dual_market_window_dst_and_unclear(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    # KR window open Tue 07:00 KST.
    wall.set(datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")))
    gate = ctrl.revalidate_dual_market(
        md06_kr=_sched("KR", window=False),
        md06_us=_sched("US"),
        used_requests_24h=0,
        token_usable_cached=True,
        token_may_need_new_issue=False,
    )
    assert gate.allowed is False
    assert gate.reason_code == "MD08_MD06_WINDOW_OPEN"

    # US DST: 2026-03-08 spring forward; 07:00 ET still in window.
    wall.set(datetime(2026, 3, 10, 7, 0, tzinfo=ZoneInfo("America/New_York")))
    observed = observe_md06_schedule(
        "US", wall(), timer_active=False, collector_lock_held=False, active_target_count=1,
    )
    assert observed.in_collection_window is True

    wall.set(QUIET)
    unclear = ctrl.revalidate_dual_market(
        md06_kr=_sched("KR", clarity="UNCLEAR"),
        md06_us=_sched("US"),
        used_requests_24h=0,
        token_usable_cached=True,
        token_may_need_new_issue=False,
    )
    assert unclear.allowed is False
    assert unclear.reason_code == "MD08_MD06_SCHEDULE_UNCLEAR"


def test_concurrent_start_and_lock_contention_timeout_release(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path, lock_timeout=0.2)
    held = Event()
    release = Event()

    def holder():
        with acquire_md06_collector_lock(md06, timeout_seconds=1.0, sleeper=lambda s: None):
            held.set()
            release.wait(2.0)

    t = Thread(target=holder)
    t.start()
    assert held.wait(1.0)
    with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_LOCK_TIMEOUT"):
        with ctrl.execution_lock():
            pass
    release.set()
    t.join(2.0)
    # Safe release: subsequent acquire succeeds.
    with ctrl.execution_lock():
        job = ctrl.start_or_resume_wait()
        assert job.state == "RUNNING"
    # Duplicate RUNNING start blocked.
    with ctrl.execution_lock():
        with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_DUPLICATE_RUN"):
            ctrl.start_or_resume_wait()
    assert (md06 / MD06_COLLECTOR_LOCK).is_file()
    # No MD06 attempt markers created.
    assert list(md06.glob("md06-*-*.attempted")) == []


def test_lock_order_requires_execution_lock_for_mutations(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_LOCK_REQUIRED"):
        ctrl.start_or_resume_wait()
    with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_LOCK_REQUIRED"):
        ctrl.recover_stale_running(KR_KEY)


def test_cap40_manual60_md06_reserve_and_token_gap(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path, request_cap=MANUAL_REQUEST_CAP)
    # used=39 with MD06 reserve targets leaves no MD08 spend under effective 40.
    fire = QUIET + timedelta(hours=20)
    gate = ctrl.revalidate_dual_market(
        md06_kr=_sched("KR", targets=2, fire=fire),
        md06_us=_sched("US", targets=2, fire=fire),
        used_requests_24h=39,
        token_usable_cached=True,
        token_may_need_new_issue=False,
    )
    assert gate.allowed is False
    assert gate.budget is not None
    assert gate.budget.effective_cap == 40
    assert gate.reason_code == "MD08_BUDGET_RESERVATION_SHORTFALL"

    # Token gap / new issue default forbidden when allow_new_token=False.
    denied = Md08ExecutionSafetyController(
        md06_state_dir=md06,
        progress_store=store,
        shared_state=shared,
        enabled=True,
        allow_new_token=False,
        approval=APPROVAL,
        clock=wall,
        sleeper=lambda _s: None,
    )
    token_gate = denied.revalidate_dual_market(
        md06_kr=_sched("KR"),
        md06_us=_sched("US"),
        used_requests_24h=0,
        token_usable_cached=False,
        token_may_need_new_issue=True,
    )
    assert token_gate.allowed is False
    assert token_gate.reason_code == "MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED"


def test_pre_http_toctou_clears_intent_without_replay_burn(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path, allow_token=True)
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        # Seed a usable token so call_quote path is reachable after spacing fail.
        shared.call_quote(
            KEY, stub, path=KR_DAILY_PATH, tr_id="FHKST03010100",
            params={"a": "1"}, live_enabled=True, allow_new_token=True,
        )
        # Immediate second attempt hits spacing under flock preflight.
        with pytest.raises(ExecutionSafetyError, match="MD08_PREFLIGHT_SPACING"):
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=stub,
                path=KR_DAILY_PATH, tr_id="FHKST03010100",
                params={"FID_INPUT_DATE_1": "20260101", "FID_INPUT_DATE_2": "20260131"},
                md06_kr=_sched("KR"), md06_us=_sched("US"), live_enabled=True,
            )
    progress = store.load_progress(KR_KEY)
    assert progress.http_intent_phase == "NONE"
    assert progress.same_window_resume_count == 0
    assert store.load_job().state == "PAUSED"
    # Wait resume does not burn.
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
    assert store.load_progress(KR_KEY).same_window_resume_count == 0


def test_crash_around_intent_replay_eligible_and_max3(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        store.record_http_intent(KR_KEY)
        assert store.load_progress(KR_KEY).http_intent_phase == "INTENT_RECORDED"
        # Unclear crash: recover under execution lock burns one replay.
        ctrl.recover_stale_running(KR_KEY)
    assert store.load_progress(KR_KEY).same_window_resume_count == 1
    assert store.load_progress(KR_KEY).http_intent_phase == "NONE"
    # Peer not charged.
    assert store.load_progress(US_KEY).same_window_resume_count == 0

    with ctrl.execution_lock():
        # Drive real HTTP → REQUEST_ATTEMPTED → forbid wait resume.
        shared.call_quote(
            KEY, stub, path=KR_DAILY_PATH, tr_id="FHKST03010100",
            params={"a": "1"}, live_enabled=True, allow_new_token=True,
        )
        wall.advance(MIN_QUOTE_GAP + 0.01)
        ctrl.authorized_http_get(
            key=KR_KEY, credentials=KEY, transport=stub,
            path=KR_DAILY_PATH, tr_id="FHKST03010100",
            params={"FID_INPUT_DATE_1": "20260101", "FID_INPUT_DATE_2": "20260131"},
            md06_kr=_sched("KR"), md06_us=_sched("US"), live_enabled=True,
        )
        assert store.load_progress(KR_KEY).http_intent_phase == "REQUEST_ATTEMPTED"
        store.pause(reason="MD08_HTTP_ATTEMPT_INTERRUPTED")
        with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_RESUME_BYPASS_FORBIDDEN"):
            store.resume()
        ctrl.resume_http_replay(KR_KEY)

    # Max 3 real replays for KR only.
    with ctrl.execution_lock():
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


def test_wait_resume_loops_do_not_burn(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        for reason in (
            "MD08_BUDGET_RESERVATION_SHORTFALL",
            "MD08_TOKEN_NOT_READY_GAP",
            "MD08_MD06_WINDOW_OPEN",
        ):
            ctrl.pause_wait(reason=reason)
            ctrl.start_or_resume_wait()
    assert store.load_progress(KR_KEY).same_window_resume_count == 0
    assert store.load_progress(US_KEY).same_window_resume_count == 0


def test_peer_isolation_cancel_terminal_approval_mismatch(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        store.record_http_intent(KR_KEY)
        store.mark_http_request_attempted(KR_KEY)
        store.pause(reason="MD08_HTTP_ATTEMPT_INTERRUPTED")
        # US peer wait-resumes without burn when KR HTTP-replays.
        before_us = store.load_progress(US_KEY).same_window_resume_count
        ctrl.resume_http_replay(KR_KEY)
        assert store.load_progress(KR_KEY).same_window_resume_count == 1
        assert store.load_progress(US_KEY).same_window_resume_count == before_us
        ctrl.cancel(reason="MD08_CANCELLED_BY_OWNER")
    assert store.load_job().state == "CANCELLED"
    with ctrl.execution_lock():
        with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_TERMINAL_JOB|MD08_PROGRESS"):
            try:
                ctrl.start_or_resume_wait()
            except ProgressStoreError as exc:
                raise ExecutionSafetyError(str(exc)) from exc

    # Approval mismatch / scope mutation forbidden.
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


def test_atomic_state_schema_http_intent_and_live_disabled(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_LIVE_DISABLED"):
            ctrl.authorized_http_get(
                key=KR_KEY, credentials=KEY, transport=stub,
                path=KR_DAILY_PATH, tr_id="FHKST03010100",
                params={"FID_INPUT_DATE_1": "20260101", "FID_INPUT_DATE_2": "20260131"},
                md06_kr=_sched("KR"), md06_us=_sched("US"), live_enabled=False,
            )
    assert stub.calls == []
    import json
    data = json.loads((tmp_path / "md08" / STATE_FILE).read_text(encoding="utf-8"))
    row = data["instruments"][KR_KEY]
    assert row["http_intent_phase"] == "NONE"
    assert "http_intent_window_index" in row
    assert "http_intent_attempt_id" in row


def test_successful_authorized_http_marks_attempted(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    stub = StubTransport()
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        result = ctrl.authorized_http_get(
            key=KR_KEY, credentials=KEY, transport=stub,
            path=KR_DAILY_PATH, tr_id="FHKST03010100",
            params={"FID_INPUT_DATE_1": "20260101", "FID_INPUT_DATE_2": "20260131"},
            md06_kr=_sched("KR"), md06_us=_sched("US"), live_enabled=True,
        )
    assert result["rt_cd"] == "0"
    assert any(path == KR_DAILY_PATH for _, path in stub.calls)
    assert store.load_progress(KR_KEY).http_intent_phase == "REQUEST_ATTEMPTED"
    # Token POST may occur; still no MD06 markers.
    assert list(md06.glob("md06-*-*.attempted")) == []


def test_stale_running_recovery_blocks_without_lock(tmp_path: Path):
    ctrl, store, shared, md06, wall = _controller(tmp_path)
    with ctrl.execution_lock():
        ctrl.start_or_resume_wait()
        store.record_http_intent(KR_KEY)
    with pytest.raises(ExecutionSafetyError, match="MD08_EXEC_LOCK_REQUIRED"):
        ctrl.recover_stale_running(KR_KEY)
    with ctrl.execution_lock():
        ctrl.recover_stale_running(KR_KEY)
    assert store.load_progress(KR_KEY).same_window_resume_count == 1
