"""MD08C3 collector runtime / HTTPS adapter / process isolation tests.

Local mock HTTPS/loopback, synthetic schedule/clock/ledger, temp state.
No live KIS, tokens, or ops DB. Isolated PG covered separately.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import sys
import threading
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.auth_models import AuthBase
from app.kis_readonly import KR_DAILY_PATH, TOKEN_PATH, KisHttpsTransport
from app.kis_shared_state import KisSharedState
from app.md08_collector_cli import main as cli_main
from app.md08_collector_runtime import (
    ENV_OPS_LIVE_HTTPS,
    ENV_OWNER_APPROVAL_ID,
    PILOT_SCOPE,
    RuntimeErrorCode,
    build_ops_bundle,
    build_pilot_approval,
    plan_pilot_job,
    run_isolated_worker,
    safe_status_line,
    verify_runtime_gates,
    worker_argv_for_command,
)
from app.md08_execution_safety import ENV_ENABLED, Md08ExecutionSafetyController
from app.md08_https_adapter import (
    HttpsAdapterError,
    Md08KisHttpsAdapter,
    assert_pilot_raw_binding,
)
from app.md08_instrument_resolve import (
    assert_ops_resolver,
    make_session_factory_resolver,
)
from app.md08_long_history_collector import (
    C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED,
    C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED,
    LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE,
    PILOT_DB_IDENTITIES,
    BoundPilotInstrument,
    CollectorError,
    Md08LongHistoryCollector,
    live_activation_timeouts_ready,
    ops_live_https_authorized,
    require_synthetic_transport,
    require_transport_for_mode,
)
from app.md08_long_history_planner import (
    MD08C_CONTRACT,
    CalendarWindow,
    Md06ScheduleInput,
    PilotApproval,
    plan_instrument,
)
from app.md08_md06_observation import (
    Md06ObservationError,
    Md06RealtimeScheduleProvider,
    next_scheduled_fire,
    probe_md06_collector_lock_held_by_other,
    read_md06_schedule_config,
    synthetic_quiet_facts,
    validate_shared_state_directory,
)
from app.md08_process_isolation import (
    ProcessIsolationError,
    assert_flock_not_released_while_worker_alive,
    run_with_hard_timeout,
)
from app.md08_progress_store import Md08ProgressStore, instrument_key
from app.portfolio_models import Instrument, TrackedInstrument

APPROVAL = PilotApproval(
    scope="PILOT_1Y_005930_AAPL",
    approval_id="owner-pilot-1y-c3-001",
    approved_depth="1Y",
    approved_instruments=(("KR", "005930"), ("US", "AAPL")),
)
KR_KEY = instrument_key("KR", "005930")
US_KEY = instrument_key("US", "AAPL")
QUIET = datetime(2026, 12, 1, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))


def _private_dirs(tmp_path: Path):
    md06 = tmp_path / "md06"
    md08 = tmp_path / "md08"
    md06.mkdir(parents=True, mode=0o700)
    md08.mkdir(parents=True, mode=0o700)
    return md06, md08


def _write_schedule(md06: Path, *, enabled=True):
    path = md06 / "md06-schedule.json"
    path.write_text(json.dumps({
        "enabled": enabled,
        "allow_new_token": False,
        "backend_image": "sha256:" + ("a" * 64),
    }))
    os.chmod(path, 0o600)


# --- Gates / default OFF ---

def test_c3_hard_timeout_flag_and_live_default_off(monkeypatch):
    monkeypatch.delenv(ENV_ENABLED, raising=False)
    monkeypatch.delenv(ENV_OPS_LIVE_HTTPS, raising=False)
    monkeypatch.delenv(ENV_OWNER_APPROVAL_ID, raising=False)
    assert C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED is True
    assert C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED is True
    assert live_activation_timeouts_ready() is True
    assert LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE is False
    assert ops_live_https_authorized() is False
    assert MD08C_CONTRACT.c3_process_hard_timeout_implemented is True
    assert MD08C_CONTRACT.c3_ops_live_requires_separate_owner_approval is True
    assert MD08C_CONTRACT.c3_alone_constants_do_not_authorize_live is True
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_DISABLED"):
        verify_runtime_gates(approval=APPROVAL)


def test_ops_live_requires_all_runtime_envs(monkeypatch):
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.delenv(ENV_OPS_LIVE_HTTPS, raising=False)
    monkeypatch.delenv(ENV_OWNER_APPROVAL_ID, raising=False)
    assert ops_live_https_authorized() is False
    monkeypatch.setenv(ENV_OPS_LIVE_HTTPS, "yes")
    assert ops_live_https_authorized() is False  # missing approval id
    monkeypatch.setenv(ENV_OWNER_APPROVAL_ID, APPROVAL.approval_id)
    assert ops_live_https_authorized() is True
    # Constants alone still forbidden
    assert LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE is False


def test_cli_default_off_and_missing_approval(tmp_path: Path, monkeypatch):
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.delenv(ENV_ENABLED, raising=False)
    code = cli_main([
        "start", "--approval-id", APPROVAL.approval_id,
        "--confirm-owner-command",
        "--md06-dir", str(md06), "--progress-dir", str(md08),
    ])
    assert code != 0


def test_cli_tampered_wrong_instrument(tmp_path: Path, monkeypatch):
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.setenv(ENV_ENABLED, "yes")
    store = Md08ProgressStore(md08)
    plan_pilot_job(store, approval=APPROVAL, target_end=date(2026, 12, 1))
    code = cli_main([
        "resume", "--approval-id", APPROVAL.approval_id,
        "--confirm-owner-command",
        "--instrument", "KR:000660",
        "--md06-dir", str(md06), "--progress-dir", str(md08),
    ])
    assert code != 0


def test_plan_and_status_readonly(tmp_path: Path, monkeypatch):
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.delenv(ENV_ENABLED, raising=False)
    code = cli_main([
        "plan", "--approval-id", APPROVAL.approval_id,
        "--target-end", "2026-12-01",
        "--md06-dir", str(md06), "--progress-dir", str(md08),
    ])
    assert code == 0
    # status without DB session factory would fail in ops — unit path uses plan only.
    status = safe_status_line(
        type("S", (), {
            "enabled": False, "ops_live_authorized": False,
            "c2_timeout": True, "c3_hard_timeout": True, "timeouts_ready": True,
            "job_state": "PENDING", "approval_id": APPROVAL.approval_id,
            "instrument_states": {KR_KEY: "PENDING", US_KEY: "PENDING"},
            "pause_reason": None,
        })()
    )
    assert "MD08C3_STATUS=PENDING" in status
    assert "token" not in status.lower()


# --- Process isolation ---

def test_hard_timeout_term_then_kill_and_exit():
    # Child ignores SIGTERM briefly then exits on SIGKILL.
    script = (
        "import signal,time,sys\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "time.sleep(30)\n"
    )
    result = run_with_hard_timeout(
        [sys.executable, "-c", script],
        hard_timeout_seconds=0.4,
        term_grace_seconds=0.2,
        kill_wait_seconds=2.0,
    )
    assert result.timed_out is True
    assert result.term_sent is True
    assert result.kill_sent is True
    assert result.child_exited is True
    assert result.process_group_exited is True
    assert result.status_code == "HARD_TIMEOUT"


def test_parent_fault_preserves_intent_contract(tmp_path: Path):
    md06, md08 = _private_dirs(tmp_path)
    store = Md08ProgressStore(md08)
    plans = (
        plan_instrument("KR", "005930", target_end=date(2026, 12, 1), depth="1Y", approval=APPROVAL),
        plan_instrument("US", "AAPL", target_end=date(2026, 12, 1), depth="1Y", approval=APPROVAL),
    )
    store.create_job(approval=APPROVAL, plans=plans)
    store.start()
    store.record_http_intent(KR_KEY)
    store.mark_http_request_attempted(KR_KEY)
    progress = store.load_progress(KR_KEY)
    assert progress.http_intent_phase == "REQUEST_ATTEMPTED"
    # Explicit recover only — no auto retry.
    shared = KisSharedState(md06)
    ctrl = Md08ExecutionSafetyController(
        md06_state_dir=md06, progress_store=store, shared_state=shared,
        enabled=True, approval=APPROVAL, clock=lambda: QUIET,
        sleeper=lambda _s: None,
    )
    with ctrl.execution_lock():
        job = ctrl.recover_stale_running(KR_KEY)
    assert job.state == "RUNNING"
    after = store.load_progress(KR_KEY)
    # Recovery rotates attempt; intent cleared only via explicit recover path.
    assert after.current_attempt_id != progress.current_attempt_id
    assert after.http_intent_phase == "NONE"


def test_flock_release_while_worker_alive_forbidden():
    with pytest.raises(ProcessIsolationError, match="MD08_C3_FLOCK_RELEASE_WHILE_WORKER_ALIVE"):
        assert_flock_not_released_while_worker_alive(
            worker_alive=True, flock_release_attempted=True,
        )


def test_isolated_worker_echo():
    result = run_isolated_worker(
        worker_argv_for_command("worker-echo"),
        hard_timeout_seconds=10.0,
    )
    assert result.timed_out is False
    assert "MD08C3_WORKER_ECHO_OK" in result.stdout


# --- HTTPS adapter (mock / no outbound KIS) ---

class _FakeConn:
    def __init__(self, host, port, timeout=None, **kwargs):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock = None
        self._closed = False
        self._response = None

    def connect(self):
        return None

    def request(self, method, path, body=None, headers=None):
        self._response = _FakeReply()

    def getresponse(self):
        time.sleep(0.05)
        return self._response

    def close(self):
        self._closed = True


class _FakeReply:
    status = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self):
        self._payload = b'{"rt_cd":"0","output2":[]}'
        self._sent = False

    def read(self, n=-1):
        if self._sent:
            return b""
        self._sent = True
        if n is None or n < 0:
            return self._payload
        return self._payload[:n]


def test_https_adapter_blocked_without_outbound():
    adapter = Md08KisHttpsAdapter(outbound_enabled=False)
    with pytest.raises(HttpsAdapterError, match="MD08_C3_LIVE_HTTPS_DISABLED"):
        adapter("GET", KR_DAILY_PATH, {}, params={"FID_COND_MRKT_DIV_CODE": "J"})
    assert adapter.call_count == 0


def test_https_adapter_allowlist_and_mock_factory(monkeypatch):
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.setenv(ENV_OPS_LIVE_HTTPS, "yes")
    monkeypatch.setenv(ENV_OWNER_APPROVAL_ID, APPROVAL.approval_id)
    adapter = Md08KisHttpsAdapter(
        outbound_enabled=True,
        connection_factory=_FakeConn,
        overall_timeout=5.0,
    )
    with pytest.raises(HttpsAdapterError, match="MD08_C3_PATH_NOT_ALLOWED"):
        adapter("GET", "/uapi/not-allowed", {})
    out = adapter("POST", TOKEN_PATH, {"content-type": "application/json"}, body={
        "grant_type": "client_credentials", "appkey": "x", "appsecret": "y",
    })
    assert out["rt_cd"] == "0"
    assert adapter.call_count == 1


def test_https_adapter_cancel_closes_connection():
    started = threading.Event()

    class SlowConn(_FakeConn):
        def getresponse(self):
            started.set()
            time.sleep(2.0)
            return _FakeReply()

    adapter = Md08KisHttpsAdapter(
        outbound_enabled=True,
        connection_factory=SlowConn,
        overall_timeout=5.0,
        body_timeout=5.0,
        response_timeout=5.0,
    )

    box: dict[str, object] = {}

    def worker():
        try:
            adapter("POST", TOKEN_PATH, {}, body={
                "grant_type": "client_credentials", "appkey": "x", "appsecret": "y",
            })
        except Exception as exc:  # noqa: BLE001
            box["err"] = exc

    t = threading.Thread(target=worker)
    t.start()
    assert started.wait(2.0)
    adapter.cancel_in_flight()
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert isinstance(box.get("err"), HttpsAdapterError)


def test_bare_kis_https_still_blocked_without_adapter_marker(monkeypatch):
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.setenv(ENV_OPS_LIVE_HTTPS, "yes")
    monkeypatch.setenv(ENV_OWNER_APPROVAL_ID, APPROVAL.approval_id)
    assert ops_live_https_authorized() is True
    with pytest.raises(CollectorError, match="MD08_C2_LIVE_HTTPS_BLOCKED_UNTIL_C3"):
        require_synthetic_transport(KisHttpsTransport(timeout=5.0))


def test_live_adapter_requires_ops_auth(monkeypatch):
    monkeypatch.delenv(ENV_OPS_LIVE_HTTPS, raising=False)
    adapter = Md08KisHttpsAdapter(outbound_enabled=True)
    with pytest.raises(CollectorError, match="MD08_C3_LIVE_HTTPS_NOT_AUTHORIZED"):
        require_transport_for_mode(adapter, live=True)


def test_pilot_raw_binding():
    window = CalendarWindow(date(2026, 11, 1), date(2026, 11, 30))
    assert_pilot_raw_binding(key=KR_KEY, exchange_mic="XKRX", window=window)
    with pytest.raises(HttpsAdapterError):
        assert_pilot_raw_binding(key="KR:000660", exchange_mic="XKRX", window=window)


# --- MD06 observation ---

def test_md06_schedule_missing_fail_closed(tmp_path: Path):
    md06, _ = _private_dirs(tmp_path)
    provider = Md06RealtimeScheduleProvider(
        md06,
        timer_facts=lambda: synthetic_quiet_facts(QUIET),
        require_schedule_config=True,
        now=lambda: QUIET,
    )
    kr, us = provider()
    assert kr.schedule_clarity == "UNCLEAR"
    assert us.schedule_clarity == "UNCLEAR"


def test_md06_own_lock_not_treated_as_md06_running(tmp_path: Path):
    md06, _ = _private_dirs(tmp_path)
    _write_schedule(md06)
    lock_path = md06 / "md06-collector.lock"
    lock_path.touch()
    os.chmod(lock_path, 0o600)
    # Self holds → False
    assert probe_md06_collector_lock_held_by_other(md06, self_holds_lock=True) is False
    provider = Md06RealtimeScheduleProvider(
        md06,
        timer_facts=lambda: synthetic_quiet_facts(QUIET),
        self_holds_lock=lambda: True,
        active_target_counts=lambda: (2, 2),
        now=lambda: QUIET,
    )
    kr, us = provider()
    assert kr.collector_lock_held is False
    assert us.collector_lock_held is False
    assert kr.schedule_clarity == "KNOWN"


def test_md06_stale_status_unclear(tmp_path: Path):
    md06, _ = _private_dirs(tmp_path)
    _write_schedule(md06)
    stale = QUIET - timedelta(days=3)
    path = md06 / "md06-last-KR.json"
    path.write_text(json.dumps({
        "market": "KR",
        "recorded_at": stale.isoformat(),
        "status": "COMPLETE",
        "counts": None,
    }))
    os.chmod(path, 0o600)
    provider = Md06RealtimeScheduleProvider(
        md06,
        timer_facts=lambda: synthetic_quiet_facts(QUIET),
        active_target_counts=lambda: (1, 1),
        now=lambda: QUIET,
    )
    kr, us = provider()
    assert kr.schedule_clarity == "UNCLEAR"


def test_md06_dual_market_dst_next_fire():
    # US fall-back neighborhood: fire times are timezone-aware.
    before = datetime(2026, 11, 1, 12, 0, tzinfo=ZoneInfo("America/New_York"))
    fire = next_scheduled_fire("US", before)
    assert fire.tzinfo is not None
    assert fire > before
    kr_fire = next_scheduled_fire("KR", QUIET)
    assert kr_fire.tzinfo is not None


def test_md06_timer_active_priority(tmp_path: Path):
    md06, _ = _private_dirs(tmp_path)
    _write_schedule(md06)
    facts = synthetic_quiet_facts(QUIET, kr_timer=True, us_timer=False)
    provider = Md06RealtimeScheduleProvider(
        md06,
        timer_facts=lambda: facts,
        active_target_counts=lambda: (2, 2),
        now=lambda: QUIET,
    )
    kr, us = provider()
    assert kr.timer_active is True
    assert us.timer_active is False


def test_shared_state_path_perms(tmp_path: Path):
    bad = tmp_path / "bad"
    bad.mkdir(mode=0o755)
    with pytest.raises(Md06ObservationError, match="MD08_C3_STATE_PERMS_INVALID"):
        validate_shared_state_directory(bad)
    md06, _ = _private_dirs(tmp_path)
    _write_schedule(md06)
    cfg = read_md06_schedule_config(md06)
    assert cfg["enabled"] is True


# --- Instrument resolve (sqlite) ---

def test_session_factory_resolver_pilot_only(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    AuthBase.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        kr = Instrument(
            id=uuid4(), market="KR", exchange_mic="XKRX", symbol="005930",
            normalized_symbol="005930", name="Samsung", currency="KRW",
            asset_type="STOCK", timezone="Asia/Seoul", active=True,
        )
        us = Instrument(
            id=uuid4(), market="US", exchange_mic="XNAS", symbol="AAPL",
            normalized_symbol="AAPL", name="Apple", currency="USD",
            asset_type="STOCK", timezone="America/New_York", active=True,
        )
        session.add_all([kr, us])
        session.add(TrackedInstrument(id=uuid4(), instrument_id=kr.id, kind="WATCH"))
        session.add(TrackedInstrument(id=uuid4(), instrument_id=us.id, kind="WATCH"))
        session.commit()
    finally:
        session.close()

    resolver = make_session_factory_resolver(lambda: SessionLocal())
    assert_ops_resolver(resolver)
    bound = resolver(KR_KEY)
    assert bound.identity == PILOT_DB_IDENTITIES[KR_KEY]
    with pytest.raises(CollectorError, match="MD08_C3_INSTRUMENT_OUTSIDE_PILOT"):
        resolver("KR:000660")


def test_ops_bundle_rejects_fake_resolver(tmp_path: Path, monkeypatch):
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.setenv(ENV_ENABLED, "yes")
    engine = create_engine(f"sqlite:///{tmp_path / 'x.db'}")
    AuthBase.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    with pytest.raises(CollectorError, match="MD08_C3_OPS_RESOLVER_REQUIRED"):
        Md08LongHistoryCollector(
            controller=Md08ExecutionSafetyController(
                md06_state_dir=md06,
                progress_store=Md08ProgressStore(md08),
                shared_state=KisSharedState(md06),
                enabled=True,
                approval=APPROVAL,
                clock=lambda: QUIET,
                sleeper=lambda _s: None,
            ),
            progress_store=Md08ProgressStore(md08),
            resolve_instrument=lambda key: BoundPilotInstrument(
                key=key, instrument_id=uuid4(), identity=PILOT_DB_IDENTITIES[key],
            ),
            approval=APPROVAL,
            session_factory=lambda: SessionLocal(),
            enabled=True,
            ops_path=True,
        )


def test_build_ops_bundle_zero_outbound(tmp_path: Path, monkeypatch):
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.delenv(ENV_OPS_LIVE_HTTPS, raising=False)
    engine = create_engine(f"sqlite:///{tmp_path / 'b.db'}")
    AuthBase.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    quiet = (
        Md06ScheduleInput(
            market="KR", in_collection_window=False, timer_active=False,
            collector_lock_held=False, active_target_count=0,
        ),
        Md06ScheduleInput(
            market="US", in_collection_window=False, timer_active=False,
            collector_lock_held=False, active_target_count=0,
        ),
    )
    bundle = build_ops_bundle(
        md06_dir=md06,
        progress_dir=md08,
        session_factory=lambda: SessionLocal(),
        approval=APPROVAL,
        outbound_https=False,
        schedule_provider=lambda: quiet,
    )
    assert bundle.transport.outbound_enabled is False
    assert bundle.transport.call_count == 0
    assert ops_live_https_authorized() is False


def test_approval_id_builder_rejects_tamper():
    with pytest.raises(RuntimeErrorCode):
        build_pilot_approval("bad id")
    ok = build_pilot_approval("owner-ok-1")
    assert ok.scope == PILOT_SCOPE
