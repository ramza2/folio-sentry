"""MD08C3 collector runtime / HTTPS adapter / process isolation tests.

Real process/flock/intent, loopback-style delayed/trickle HTTPS via injected
connection factory, synthetic supervised collect path. No live KIS, tokens, or
ops MiniPC DB. Isolated PG covered separately.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.auth_models import AuthBase
from app.kis_readonly import KR_DAILY_PATH, TOKEN_PATH, KisCredentials, KisHttpsTransport
from app.kis_shared_state import KisSharedState
from app.md08_collector_cli import main as cli_main
from app.md08_collector_runtime import (
    ENV_OPS_LIVE_HTTPS,
    ENV_OWNER_APPROVAL_ID,
    ENV_SUPERVISOR_PERMIT,
    ENV_SYNTHETIC_INTEGRATION,
    ENV_SYNTHETIC_SQLITE,
    ENV_SYNTHETIC_WALL_CLOCK,
    PILOT_SCOPE,
    RuntimeErrorCode,
    SupervisorPermit,
    build_ops_bundle,
    build_pilot_approval,
    collect_one_window_ops,
    create_pilot_job,
    merge_isolated_env,
    mint_supervisor_permit,
    plan_pilot_job,
    preview_pilot_plan,
    resolve_ops_wall_clock,
    run_isolated_worker,
    safe_status_line,
    verify_runtime_gates,
    worker_argv_for_command,
)
from app.md08_long_history_planner import md06_collection_window_open
from app.md08_execution_safety import (
    ENV_ALLOW_NEW_TOKEN,
    ENV_ENABLED,
    MD06_HEADROOM_SECONDS,
    Md08ExecutionSafetyController,
)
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
    MAX_HARD_TIMEOUT_SECONDS,
    ProcessIsolationError,
    assert_flock_not_released_while_worker_alive,
    clamp_hard_timeout_seconds,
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
# Tue 08:00 KST — KR MD06 collection window open (06:00–12:00); US still closed.
MD06_OPEN = datetime(2026, 12, 1, 8, 0, tzinfo=ZoneInfo("Asia/Seoul"))
CREDS = KisCredentials("synthetic-appkey", "synthetic-appsecret")
assert md06_collection_window_open("KR", QUIET) is False
assert md06_collection_window_open("US", QUIET) is False
assert md06_collection_window_open("KR", MD06_OPEN) is True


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


def _quiet_schedule():
    return (
        Md06ScheduleInput(
            market="KR", in_collection_window=False, timer_active=False,
            collector_lock_held=False, active_target_count=0,
            schedule_clarity="KNOWN", next_timer_fire_at=None,
        ),
        Md06ScheduleInput(
            market="US", in_collection_window=False, timer_active=False,
            collector_lock_held=False, active_target_count=0,
            schedule_clarity="KNOWN", next_timer_fire_at=None,
        ),
    )


def _seed_pilot_db(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'pilot.db'}")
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
    return lambda: SessionLocal()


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
    assert MAX_HARD_TIMEOUT_SECONDS < MD06_HEADROOM_SECONDS
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_DISABLED"):
        verify_runtime_gates(approval=APPROVAL)


def test_ops_live_requires_all_runtime_envs(monkeypatch):
    from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED

    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.delenv(ENV_OPS_LIVE_HTTPS, raising=False)
    monkeypatch.delenv(ENV_OWNER_APPROVAL_ID, raising=False)
    assert ops_live_https_authorized() is False
    monkeypatch.setenv(ENV_OPS_LIVE_HTTPS, "yes")
    assert ops_live_https_authorized() is False  # missing approval id
    monkeypatch.setenv(ENV_OWNER_APPROVAL_ID, APPROVAL.approval_id)
    # Offline runtime: activation constant False ⇒ env alone never authorizes.
    assert MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is False
    assert ops_live_https_authorized() is False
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


def test_plan_preview_is_readonly(tmp_path: Path, monkeypatch):
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.delenv(ENV_ENABLED, raising=False)
    before = list(md08.iterdir()) if md08.exists() else []
    code = cli_main([
        "plan", "--approval-id", APPROVAL.approval_id,
        "--target-end", "2026-12-01",
        "--md06-dir", str(md06), "--progress-dir", str(md08),
    ])
    assert code == 0
    after = list(md08.iterdir()) if md08.exists() else []
    assert after == before  # no durable job artifacts
    preview = preview_pilot_plan(approval=APPROVAL, target_end=date(2026, 12, 1))
    assert preview.durable_job_created is False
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


def test_plan_create_requires_confirm_and_enabled(tmp_path: Path, monkeypatch):
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.setenv(ENV_ENABLED, "yes")
    code = cli_main([
        "plan-create", "--approval-id", APPROVAL.approval_id,
        "--target-end", "2026-12-01",
        "--md06-dir", str(md06), "--progress-dir", str(md08),
    ])
    assert code != 0  # missing --confirm-owner-command
    code = cli_main([
        "plan-create", "--approval-id", APPROVAL.approval_id,
        "--confirm-owner-command",
        "--target-end", "2026-12-01",
        "--md06-dir", str(md06), "--progress-dir", str(md08),
    ])
    assert code == 0
    store = Md08ProgressStore(md08)
    job = store.load_job()
    assert job.approval_id == APPROVAL.approval_id
    assert job.approval_scope == PILOT_SCOPE


# --- Process isolation (real processes) ---

def test_hard_timeout_term_then_kill_and_exit():
    script = (
        "import signal,time\n"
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


def test_descendant_survives_child_exit_is_killed():
    """Child forks a TERM-ignoring grandchild then exits — group must be reaped."""
    script = (
        "import os,signal,time\n"
        "if os.fork() == 0:\n"
        "  signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "  time.sleep(60)\n"
        "  os._exit(0)\n"
        "time.sleep(0.15)\n"
        "os._exit(0)\n"
    )
    result = run_with_hard_timeout(
        [sys.executable, "-c", script],
        hard_timeout_seconds=5.0,
        term_grace_seconds=0.3,
        kill_wait_seconds=3.0,
    )
    # Normal child exit with live descendant → escalate path.
    assert result.child_exited is True
    assert result.process_group_exited is True
    assert result.kill_sent is True or result.term_sent is True


def test_stdout_flood_is_truncated_and_does_not_hang():
    script = (
        "import sys\n"
        "sys.stdout.write('x' * 200000)\n"
        "sys.stdout.flush()\n"
    )
    result = run_with_hard_timeout(
        [sys.executable, "-c", script],
        hard_timeout_seconds=5.0,
        max_stdout_bytes=2048,
    )
    assert result.timed_out is False
    assert result.stdout_truncated is True
    assert len(result.stdout.encode("utf-8")) <= 2048


def test_parent_sigterm_kills_child_group():
    # Signal handlers only fire on the main thread — deliver SIGTERM while
    # run_with_hard_timeout is blocking on this thread.
    script = "import time\ntime.sleep(30)\n"

    def boom():
        time.sleep(0.35)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=boom, daemon=True).start()
    result = run_with_hard_timeout(
        [sys.executable, "-c", script],
        hard_timeout_seconds=10.0,
        term_grace_seconds=0.3,
        kill_wait_seconds=2.0,
    )
    assert result.timed_out is True
    assert result.child_exited is True
    assert result.process_group_exited is True
    assert result.parent_signal == "SIGTERM"


def test_hard_timeout_reclaims_worker_flock(tmp_path: Path):
    """Worker holds exclusive flock; after hard timeout parent must acquire it."""
    lock_path = tmp_path / "worker.lock"
    lock_path.write_text("")
    marker = tmp_path / "held.marker"
    script = (
        "import fcntl,os,signal,time\n"
        f"signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"fd=os.open({str(lock_path)!r}, os.O_RDWR)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        f"open({str(marker)!r},'w').write('held')\n"
        "time.sleep(60)\n"
    )
    # Ensure lock is free before start.
    fd_probe = os.open(lock_path, os.O_RDWR)
    fcntl.flock(fd_probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    fcntl.flock(fd_probe, fcntl.LOCK_UN)
    os.close(fd_probe)

    result = run_with_hard_timeout(
        [sys.executable, "-c", script],
        hard_timeout_seconds=0.5,
        term_grace_seconds=0.2,
        kill_wait_seconds=3.0,
    )
    assert marker.exists()
    assert result.timed_out is True
    assert result.child_exited is True
    assert result.process_group_exited is True
    # Parent can now take the flock — proves worker released via death.
    fd = os.open(lock_path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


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
    assert after.current_attempt_id != progress.current_attempt_id
    assert after.http_intent_phase == "NONE"


def test_flock_release_while_worker_alive_forbidden():
    with pytest.raises(ProcessIsolationError, match="MD08_C3_FLOCK_RELEASE_WHILE_WORKER_ALIVE"):
        assert_flock_not_released_while_worker_alive(
            worker_alive=True, flock_release_attempted=True,
        )


def test_hard_timeout_cannot_exceed_md06_headroom():
    assert MAX_HARD_TIMEOUT_SECONDS < MD06_HEADROOM_SECONDS
    with pytest.raises(ProcessIsolationError, match="MD08_C3_HARD_TIMEOUT_EXCEEDS_MD06_HEADROOM"):
        clamp_hard_timeout_seconds(MD06_HEADROOM_SECONDS)
    with pytest.raises(ProcessIsolationError, match="MD08_C3_HARD_TIMEOUT_EXCEEDS_MD06_HEADROOM"):
        clamp_hard_timeout_seconds(99999.0)
    with pytest.raises(ProcessIsolationError, match="MD08_C3_HARD_TIMEOUT_INVALID"):
        clamp_hard_timeout_seconds(float("inf"))
    assert clamp_hard_timeout_seconds(MAX_HARD_TIMEOUT_SECONDS) == MAX_HARD_TIMEOUT_SECONDS


def test_isolated_worker_echo():
    result = run_isolated_worker(
        worker_argv_for_command("worker-echo"),
        hard_timeout_seconds=10.0,
    )
    assert result.timed_out is False
    assert "MD08C3_WORKER_ECHO_OK" in result.stdout


def test_merge_isolated_env_rejects_mismatched_approval():
    from app.md08_collector_runtime import seal_supervisor_channel
    from app.md08_supervisor_channel import ENV_SUPERVISOR_FD
    channel = seal_supervisor_channel(approval=APPROVAL, allow_synthetic=False)
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_ISOLATED_APPROVAL_ENV_CONFLICT"):
        merge_isolated_env(
            {ENV_OWNER_APPROVAL_ID: "other-approval"},
            approval=APPROVAL,
            channel=channel,
        )
    # Re-seal because previous attempt may have closed nothing but keep fresh.
    channel = seal_supervisor_channel(approval=APPROVAL, allow_synthetic=False)
    env = merge_isolated_env({}, approval=APPROVAL, channel=channel)
    assert env[ENV_OWNER_APPROVAL_ID] == APPROVAL.approval_id
    assert env[ENV_SUPERVISOR_FD] == str(channel.read_fd)
    assert env[ENV_SUPERVISOR_PERMIT] == channel.permit.token
    os.close(channel.read_fd)


# --- HTTPS adapter (mock / absolute deadlines) ---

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

    def __init__(self, payload: bytes | None = None, headers=None):
        self._payload = payload if payload is not None else b'{"rt_cd":"0","output2":[]}'
        self._sent = False
        if headers is not None:
            self.headers = headers

    def read(self, n=-1):
        if self._sent:
            return b""
        self._sent = True
        if n is None or n < 0:
            return self._payload
        return self._payload[:n]


def test_https_adapter_blocked_without_outbound():
    # Real factory path: activation hard-block precedes outbound_enabled check.
    real = Md08KisHttpsAdapter(outbound_enabled=False)
    with pytest.raises(HttpsAdapterError, match="MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED"):
        real("GET", KR_DAILY_PATH, {}, params={"FID_COND_MRKT_DIV_CODE": "J"})
    # Injected factory (loopback/synthetic harness): outbound_enabled still gates.
    adapter = Md08KisHttpsAdapter(outbound_enabled=False, connection_factory=_FakeConn)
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


def test_https_adapter_requires_content_type():
    class NoCTConn(_FakeConn):
        def request(self, method, path, body=None, headers=None):
            self._response = _FakeReply(headers={})

    adapter = Md08KisHttpsAdapter(
        outbound_enabled=True,
        connection_factory=NoCTConn,
        overall_timeout=5.0,
    )
    with pytest.raises(HttpsAdapterError, match="MD08_C3_NON_JSON_REPLY"):
        adapter("POST", TOKEN_PATH, {}, body={
            "grant_type": "client_credentials", "appkey": "x", "appsecret": "y",
        })


def test_https_adapter_delayed_headers_overall_timeout():
    class DelayedHeaderConn(_FakeConn):
        def getresponse(self):
            time.sleep(1.2)
            return _FakeReply()

    adapter = Md08KisHttpsAdapter(
        outbound_enabled=True,
        connection_factory=DelayedHeaderConn,
        overall_timeout=0.4,
        response_timeout=0.4,
        body_timeout=5.0,
        connect_timeout=5.0,
    )
    with pytest.raises(HttpsAdapterError, match="MD08_C3_TRANSPORT_TIMEOUT"):
        adapter("POST", TOKEN_PATH, {}, body={
            "grant_type": "client_credentials", "appkey": "x", "appsecret": "y",
        })


def test_https_adapter_trickle_body_overall_timeout():
    class TrickleReply:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __init__(self):
            self._data = b'{"rt_cd":"0","output2":[]}'
            self._i = 0

        def read(self, n=-1):
            time.sleep(0.25)
            if self._i >= len(self._data):
                return b""
            ch = self._data[self._i : self._i + 1]
            self._i += 1
            return ch

    class TrickleConn(_FakeConn):
        def request(self, method, path, body=None, headers=None):
            self._response = TrickleReply()

        def getresponse(self):
            return self._response

    adapter = Md08KisHttpsAdapter(
        outbound_enabled=True,
        connection_factory=TrickleConn,
        overall_timeout=0.5,
        body_timeout=0.5,
        response_timeout=5.0,
        connect_timeout=5.0,
    )
    with pytest.raises(HttpsAdapterError, match="MD08_C3_TRANSPORT_TIMEOUT"):
        adapter("POST", TOKEN_PATH, {}, body={
            "grant_type": "client_credentials", "appkey": "x", "appsecret": "y",
        })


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
    assert ops_live_https_authorized() is False  # activation constant blocks
    with pytest.raises(CollectorError, match="MD08_C2_LIVE_HTTPS_BLOCKED_UNTIL_C3"):
        require_synthetic_transport(KisHttpsTransport(timeout=5.0))


def test_marker_only_impostor_adapter_rejected(monkeypatch):
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.setenv(ENV_OPS_LIVE_HTTPS, "yes")
    monkeypatch.setenv(ENV_OWNER_APPROVAL_ID, APPROVAL.approval_id)

    class Impostor:
        md08c3_live_https_adapter = True
        md08c3_cancellable = True
        outbound_enabled = True

        def __call__(self, *a, **k):
            return {}

    # Live mode hard-blocked by activation constant before impostor checks.
    with pytest.raises(CollectorError, match="MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED"):
        require_transport_for_mode(Impostor(), live=True)


def test_live_adapter_requires_activation_even_with_env(monkeypatch):
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.setenv(ENV_OPS_LIVE_HTTPS, "yes")
    monkeypatch.setenv(ENV_OWNER_APPROVAL_ID, APPROVAL.approval_id)
    adapter = Md08KisHttpsAdapter(outbound_enabled=True)
    with pytest.raises(CollectorError, match="MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED"):
        require_transport_for_mode(adapter, live=True)
    # Real factory path cannot be unlocked by outbound_enabled alone.
    real = Md08KisHttpsAdapter(outbound_enabled=True, connection_factory=None)
    with pytest.raises(HttpsAdapterError, match="MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED"):
        real("POST", TOKEN_PATH, {}, body={
            "grant_type": "client_credentials", "appkey": "x", "appsecret": "y",
        })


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


def test_md06_disabled_config_fail_closed(tmp_path: Path):
    md06, _ = _private_dirs(tmp_path)
    _write_schedule(md06, enabled=False)
    provider = Md06RealtimeScheduleProvider(
        md06,
        timer_facts=lambda: synthetic_quiet_facts(QUIET, kr_timer_enabled=True),
        active_target_counts=lambda: (1, 1),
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
    assert probe_md06_collector_lock_held_by_other(md06, self_holds_lock=True) is False
    provider = Md06RealtimeScheduleProvider(
        md06,
        timer_facts=lambda: synthetic_quiet_facts(QUIET),
        self_holds_lock=lambda: True,
        active_target_counts=lambda: (0, 0),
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
        timer_facts=lambda: synthetic_quiet_facts(QUIET, kr_timer_enabled=True),
        active_target_counts=lambda: (1, 1),
        now=lambda: QUIET,
    )
    kr, us = provider()
    assert kr.schedule_clarity == "UNCLEAR"


def test_md06_observation_freshness_separate_from_status(tmp_path: Path):
    md06, _ = _private_dirs(tmp_path)
    _write_schedule(md06)
    # Fresh last-status, but stale timer observation → UNCLEAR.
    path = md06 / "md06-last-KR.json"
    path.write_text(json.dumps({
        "market": "KR",
        "recorded_at": QUIET.isoformat(),
        "status": "COMPLETE",
        "counts": None,
    }))
    os.chmod(path, 0o600)
    stale_obs = QUIET - timedelta(seconds=120)
    facts = synthetic_quiet_facts(stale_obs, kr_timer_enabled=True)
    provider = Md06RealtimeScheduleProvider(
        md06,
        timer_facts=lambda: facts,
        active_target_counts=lambda: (1, 1),
        now=lambda: QUIET,
    )
    kr, _ = provider()
    assert kr.schedule_clarity == "UNCLEAR"


def test_md06_dual_market_dst_next_fire():
    before = datetime(2026, 11, 1, 12, 0, tzinfo=ZoneInfo("America/New_York"))
    fire = next_scheduled_fire("US", before)
    assert fire.tzinfo is not None
    assert fire > before
    kr_fire = next_scheduled_fire("KR", QUIET)
    assert kr_fire.tzinfo is not None


def test_md06_timer_enabled_not_service_running(tmp_path: Path):
    """timer unit enabled ≠ service executing; only service sets timer_active."""
    md06, _ = _private_dirs(tmp_path)
    _write_schedule(md06)
    facts = synthetic_quiet_facts(
        QUIET, kr_timer_enabled=True, kr_service=False, us_timer_enabled=False,
    )
    provider = Md06RealtimeScheduleProvider(
        md06,
        timer_facts=lambda: facts,
        active_target_counts=lambda: (2, 2),
        now=lambda: QUIET,
    )
    kr, us = provider()
    assert kr.schedule_clarity == "KNOWN"
    assert kr.timer_active is False  # service idle
    assert kr.next_timer_fire_at is not None
    assert us.timer_active is False


def test_md06_service_running_sets_timer_active(tmp_path: Path):
    md06, _ = _private_dirs(tmp_path)
    _write_schedule(md06)
    facts = synthetic_quiet_facts(
        QUIET, kr_timer_enabled=True, kr_service=True, us_timer_enabled=False,
    )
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
    session_factory = _seed_pilot_db(tmp_path)
    resolver = make_session_factory_resolver(session_factory)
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
    session_factory = _seed_pilot_db(tmp_path)
    bundle = build_ops_bundle(
        md06_dir=md06,
        progress_dir=md08,
        session_factory=session_factory,
        approval=APPROVAL,
        outbound_https=False,
        schedule_provider=lambda: _quiet_schedule(),
    )
    assert bundle.transport.outbound_enabled is False
    assert bundle.transport.call_count == 0
    assert ops_live_https_authorized() is False


def test_approval_id_builder_rejects_tamper():
    with pytest.raises(RuntimeErrorCode):
        build_pilot_approval("bad id")
    ok = build_pilot_approval("owner-ok-1")
    assert ok.scope == PILOT_SCOPE


# --- Supervisor / synthetic integration ---

class _StubTransport:
    md08c2_synthetic_transport = True
    md08c2_cancellable = True

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def cancel_in_flight(self) -> None:
        return None

    def __call__(self, method, path, headers, params=None, body=None):
        self.calls.append((method, path))
        if path == TOKEN_PATH:
            return {"access_token": "synthetic-token-123456", "expires_in": 86400}
        return {"rt_cd": "0", "output2": []}


def test_collect_ops_requires_supervisor_fd(tmp_path: Path, monkeypatch):
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.delenv(ENV_SUPERVISOR_PERMIT, raising=False)
    monkeypatch.delenv("FOLIOSENTRY_MD08_C3_SUPERVISOR_FD", raising=False)
    monkeypatch.delenv(ENV_OPS_LIVE_HTTPS, raising=False)
    session_factory = _seed_pilot_db(tmp_path)
    bundle = build_ops_bundle(
        md06_dir=md06,
        progress_dir=md08,
        session_factory=session_factory,
        approval=APPROVAL,
        outbound_https=False,
        schedule_provider=lambda: _quiet_schedule(),
    )
    create_pilot_job(bundle.progress, approval=APPROVAL, target_end=date(2026, 12, 1))
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_SUPERVISOR_FD_REQUIRED"):
        collect_one_window_ops(bundle, KR_KEY, credentials=CREDS, supervisor_permit=None)
    # Env token alone (even long) is not authentication.
    monkeypatch.setenv(ENV_SUPERVISOR_PERMIT, "a" * 64)
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_SUPERVISOR_FD_REQUIRED"):
        collect_one_window_ops(bundle, KR_KEY, credentials=CREDS, supervisor_permit=None)
    # Hand-built permit without FD adoption is rejected.
    bare = SupervisorPermit(
        token="b" * 32, approval_id=APPROVAL.approval_id, fd_adopted=False,
    )
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_SUPERVISOR_PERMIT_NOT_ADOPTED"):
        collect_one_window_ops(bundle, KR_KEY, credentials=CREDS, supervisor_permit=bare)


def test_cli_collect_window_without_isolated_rejected(tmp_path: Path, monkeypatch):
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.delenv(ENV_SUPERVISOR_PERMIT, raising=False)
    monkeypatch.delenv("FOLIOSENTRY_MD08_C3_SUPERVISOR_FD", raising=False)
    code = cli_main([
        "collect-window",
        "--approval-id", APPROVAL.approval_id,
        "--confirm-owner-command",
        "--instrument", KR_KEY,
        "--md06-dir", str(md06), "--progress-dir", str(md08),
    ])
    assert code != 0


def test_synthetic_wall_clock_ignored_without_synthetic_integration(monkeypatch):
    """Production/default path must ignore frozen-clock env (no policy bypass)."""
    monkeypatch.delenv(ENV_SYNTHETIC_INTEGRATION, raising=False)
    monkeypatch.setenv(ENV_SYNTHETIC_WALL_CLOCK, QUIET.isoformat())
    assert resolve_ops_wall_clock() is None
    assert resolve_ops_wall_clock(environ={
        ENV_SYNTHETIC_WALL_CLOCK: QUIET.isoformat(),
    }) is None


def test_synthetic_wall_clock_honored_only_with_integration(monkeypatch):
    monkeypatch.setenv(ENV_SYNTHETIC_INTEGRATION, "yes")
    monkeypatch.setenv(ENV_SYNTHETIC_WALL_CLOCK, QUIET.isoformat())
    clock = resolve_ops_wall_clock()
    assert clock is not None
    assert clock() == QUIET
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_SYNTHETIC_WALL_CLOCK_INVALID"):
        resolve_ops_wall_clock(environ={
            ENV_SYNTHETIC_INTEGRATION: "yes",
            ENV_SYNTHETIC_WALL_CLOCK: "not-a-timestamp",
        })
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_SYNTHETIC_WALL_CLOCK_INVALID"):
        resolve_ops_wall_clock(environ={
            ENV_SYNTHETIC_INTEGRATION: "yes",
            ENV_SYNTHETIC_WALL_CLOCK: "2026-12-01T00:00:00",  # naive
        })


def test_build_ops_bundle_production_ignores_synthetic_wall_clock_env(
    tmp_path: Path, monkeypatch,
):
    """build_ops_bundle without synthetic integration keeps real wall clock."""
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.delenv(ENV_SYNTHETIC_INTEGRATION, raising=False)
    monkeypatch.setenv(ENV_SYNTHETIC_WALL_CLOCK, QUIET.isoformat())
    monkeypatch.delenv(ENV_OPS_LIVE_HTTPS, raising=False)
    session_factory = _seed_pilot_db(tmp_path)
    bundle = build_ops_bundle(
        md06_dir=md06,
        progress_dir=md08,
        session_factory=session_factory,
        approval=APPROVAL,
        outbound_https=False,
        allow_new_token=True,
        schedule_provider=lambda: _quiet_schedule(),
    )
    now = bundle.controller._now()  # noqa: SLF001 — production-clock proof
    assert now != QUIET
    # Within a few seconds of real UTC (not frozen QUIET).
    delta = abs((datetime.now(now.tzinfo) - now).total_seconds())
    assert delta < 5


def test_synthetic_supervised_collect_empty_window(tmp_path: Path, monkeypatch):
    """FD-adopted permit → C1/C2 collect → empty DB commit (sqlite) → advance.

    Controller recomputes MD06 windows from its wall clock (not schedule
    provider flags alone), so synthetic collects must freeze a quiet clock.
    """
    from app.md08_collector_runtime import (
        adopt_sealed_permit_in_process,
        seal_supervisor_channel,
    )
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.setenv(ENV_ALLOW_NEW_TOKEN, "yes")
    monkeypatch.setenv(ENV_SYNTHETIC_INTEGRATION, "yes")
    monkeypatch.delenv(ENV_OPS_LIVE_HTTPS, raising=False)
    monkeypatch.delenv(ENV_OWNER_APPROVAL_ID, raising=False)
    session_factory = _seed_pilot_db(tmp_path)
    bundle = build_ops_bundle(
        md06_dir=md06,
        progress_dir=md08,
        session_factory=session_factory,
        approval=APPROVAL,
        outbound_https=False,
        allow_new_token=True,
        schedule_provider=lambda: _quiet_schedule(),
        clock=lambda: QUIET,
    )
    assert bundle.controller._now() == QUIET  # noqa: SLF001
    create_pilot_job(bundle.progress, approval=APPROVAL, target_end=date(2026, 12, 1))
    with bundle.controller.execution_lock():
        bundle.controller.start_or_resume_wait()
    channel = seal_supervisor_channel(approval=APPROVAL, allow_synthetic=True)
    permit = adopt_sealed_permit_in_process(channel, approval=APPROVAL)
    transport = _StubTransport()
    result = collect_one_window_ops(
        bundle, KR_KEY, credentials=CREDS,
        supervisor_permit=permit, transport=transport,
    )
    assert result.outcome == "EMPTY_ADVANCED_UNVERIFIED"
    assert result.inserted == 0
    assert result.coverage_verified is False
    assert any(path == TOKEN_PATH for _, path in transport.calls)
    progress = bundle.progress.load_progress(KR_KEY)
    assert progress.http_intent_phase == "NONE"
    assert progress.next_window_index >= 1


def test_synthetic_supervised_collect_blocked_when_md06_window_open(
    tmp_path: Path, monkeypatch,
):
    """Same synthetic path with fixed MD06-open clock must fail closed."""
    from app.md08_collector_runtime import (
        adopt_sealed_permit_in_process,
        seal_supervisor_channel,
    )
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    monkeypatch.setenv(ENV_ENABLED, "yes")
    monkeypatch.setenv(ENV_ALLOW_NEW_TOKEN, "yes")
    monkeypatch.setenv(ENV_SYNTHETIC_INTEGRATION, "yes")
    monkeypatch.delenv(ENV_OPS_LIVE_HTTPS, raising=False)
    session_factory = _seed_pilot_db(tmp_path)
    bundle = build_ops_bundle(
        md06_dir=md06,
        progress_dir=md08,
        session_factory=session_factory,
        approval=APPROVAL,
        outbound_https=False,
        allow_new_token=True,
        # Provider claims quiet, but controller recomputes from MD06_OPEN.
        schedule_provider=lambda: _quiet_schedule(),
        clock=lambda: MD06_OPEN,
    )
    create_pilot_job(bundle.progress, approval=APPROVAL, target_end=date(2026, 12, 1))
    with bundle.controller.execution_lock():
        bundle.controller.start_or_resume_wait()
    channel = seal_supervisor_channel(approval=APPROVAL, allow_synthetic=True)
    permit = adopt_sealed_permit_in_process(channel, approval=APPROVAL)
    with pytest.raises(CollectorError, match="MD08_MD06_WINDOW_OPEN"):
        collect_one_window_ops(
            bundle, KR_KEY, credentials=CREDS,
            supervisor_permit=permit, transport=_StubTransport(),
        )


def test_host_wrapper_isolates_collect_and_start():
    import importlib.util
    path = Path(__file__).resolve().parents[2] / "scripts" / "run-md08-long-history.py"
    spec = importlib.util.spec_from_file_location("md08_host_wrapper", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "collect-window" in mod.ISOLATED_COMMANDS
    assert "start" in mod.ISOLATED_COMMANDS
    assert mod.INNER_HARD_TIMEOUT_SEC <= MAX_HARD_TIMEOUT_SECONDS
    assert mod.INNER_HARD_TIMEOUT_SEC < MD06_HEADROOM_SECONDS
    assert mod.WRAPPER_EXEC_TIMEOUT_SEC > mod.INNER_HARD_TIMEOUT_SEC
    assert mod.OBS_SCHEMA == "MD08C3_MD06_OBS_FILE_V1"


def test_live_adapter_direct_call_blocked_without_ops(monkeypatch):
    monkeypatch.delenv(ENV_OPS_LIVE_HTTPS, raising=False)
    adapter = Md08KisHttpsAdapter(outbound_enabled=True)
    with pytest.raises(CollectorError, match="MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED"):
        require_transport_for_mode(adapter, live=True)
    # Injected factory + outbound_enabled=False still disabled (loopback harness).
    adapter2 = Md08KisHttpsAdapter(
        outbound_enabled=False, connection_factory=_FakeConn,
    )
    with pytest.raises(HttpsAdapterError, match="MD08_C3_LIVE_HTTPS_DISABLED"):
        adapter2("POST", TOKEN_PATH, {}, body={
            "grant_type": "client_credentials", "appkey": "x", "appsecret": "y",
        })


def test_md06_host_observation_file_roundtrip(tmp_path: Path):
    from app.md08_md06_observation import (
        read_md06_host_observation_file,
        write_md06_host_observation_file,
    )
    md06, _ = _private_dirs(tmp_path)
    _write_schedule(md06)
    facts = synthetic_quiet_facts(QUIET, kr_timer_enabled=True, us_timer_enabled=True)
    path = md06 / "md06-host-observation.json"
    write_md06_host_observation_file(path, kr=facts[0], us=facts[1], written_at=QUIET)
    kr, us = read_md06_host_observation_file(path, now=QUIET)
    assert kr.timer_active is True
    assert us.timer_active is True
    provider = Md06RealtimeScheduleProvider(
        md06,
        active_target_counts=lambda: (2, 2),
        now=lambda: QUIET,
    )
    # Default provider reads host observation file.
    out_kr, out_us = provider()
    assert out_kr.schedule_clarity == "KNOWN"
    assert out_us.schedule_clarity == "KNOWN"


def test_md06_host_observation_stale_fail_closed(tmp_path: Path):
    from app.md08_md06_observation import write_md06_host_observation_file
    md06, _ = _private_dirs(tmp_path)
    _write_schedule(md06)
    stale = QUIET - timedelta(seconds=120)
    facts = synthetic_quiet_facts(stale, kr_timer_enabled=True, us_timer_enabled=True)
    path = md06 / "md06-host-observation.json"
    write_md06_host_observation_file(path, kr=facts[0], us=facts[1], written_at=stale)
    provider = Md06RealtimeScheduleProvider(
        md06,
        active_target_counts=lambda: (1, 1),
        now=lambda: QUIET,
    )
    kr, us = provider()
    assert kr.schedule_clarity == "UNCLEAR"
    assert us.schedule_clarity == "UNCLEAR"


def test_parent_sigkill_triggers_pdeathsig_child_exit(tmp_path: Path):
    """Grandparent SIGKILLs parent; child with PDEATHSIG must not survive."""
    marker = tmp_path / "child_alive.marker"
    script = f"""
import os, signal, sys, time
# Parent process: spawn sleeper child with PDEATHSIG, then wait to be killed.
r, w = os.pipe()
pid = os.fork()
if pid == 0:
    import ctypes
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    assert libc.prctl(1, int(signal.SIGKILL)) == 0
    os.close(r)
    os.write(w, b"ready")
    os.close(w)
    time.sleep(60)
    os._exit(0)
os.close(w)
assert os.read(r, 5) == b"ready"
os.close(r)
open({str(marker)!r}, "w").write(str(pid))
time.sleep(30)
"""
    import subprocess as _sp
    parent = _sp.Popen(
        [sys.executable, "-c", script],
        start_new_session=True,
    )
    deadline = time.time() + 5.0
    while time.time() < deadline and not marker.exists():
        time.sleep(0.05)
    assert marker.exists()
    child_pid = int(marker.read_text().strip())
    os.kill(parent.pid, signal.SIGKILL)
    parent.wait(timeout=5)
    # Child must die via PDEATHSIG.
    dead = False
    for _ in range(50):
        try:
            os.kill(child_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            dead = True
            break
    assert dead is True


def test_https_phase_kernel_hard_cut_not_claimed():
    from app.md08_https_adapter import (
        PHASE_BUDGETS_APPLIED,
        PHASE_KERNEL_HARD_CUT_VERIFIED,
    )
    assert PHASE_BUDGETS_APPLIED is True
    assert PHASE_KERNEL_HARD_CUT_VERIFIED is False


def test_https_loopback_delayed_and_trickle_real_server():
    """Real loopback HTTP server — delayed headers / trickle body hit budgets."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return None

        def do_POST(self):
            mode = self.headers.get("X-Mode", "ok")
            if mode == "delay-headers":
                time.sleep(1.0)
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            body = b'{"rt_cd":"0","output2":[]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if mode == "trickle":
                for i in range(len(body)):
                    self.wfile.write(body[i : i + 1])
                    self.wfile.flush()
                    time.sleep(0.2)
            else:
                self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class LoopbackConn:
        def __init__(self, host, port_ignored, timeout=None, **kwargs):
            import http.client
            self._c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            self.sock = None
            self._closed = False

        def connect(self):
            self._c.connect()
            self.sock = self._c.sock

        def request(self, method, path, body=None, headers=None):
            self._c.request(method, path, body=body, headers=headers or {})

        def getresponse(self):
            return self._c.getresponse()

        def close(self):
            self._closed = True
            self._c.close()

    try:
        delayed = Md08KisHttpsAdapter(
            outbound_enabled=True,
            connection_factory=LoopbackConn,
            overall_timeout=0.4,
            response_timeout=0.4,
            body_timeout=5.0,
            connect_timeout=5.0,
        )
        with pytest.raises(HttpsAdapterError, match="MD08_C3_TRANSPORT_TIMEOUT"):
            delayed("POST", TOKEN_PATH, {"X-Mode": "delay-headers"}, body={
                "grant_type": "client_credentials", "appkey": "x", "appsecret": "y",
            })

        trickle = Md08KisHttpsAdapter(
            outbound_enabled=True,
            connection_factory=LoopbackConn,
            overall_timeout=0.5,
            body_timeout=0.5,
            response_timeout=5.0,
            connect_timeout=5.0,
        )
        with pytest.raises(HttpsAdapterError, match="MD08_C3_TRANSPORT_TIMEOUT"):
            trickle("POST", TOKEN_PATH, {"X-Mode": "trickle"}, body={
                "grant_type": "client_credentials", "appkey": "x", "appsecret": "y",
            })
    finally:
        server.shutdown()


def _seed_subprocess_pilot_db(tmp_path: Path) -> Path:
    from app.auth_models import AuthBase

    db_path = tmp_path / "synth.db"
    engine = create_engine(f"sqlite:///{db_path}")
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
    return db_path


def _subprocess_synth_env(tmp_path: Path, md06: Path, md08: Path, *, clock: datetime) -> dict[str, str]:
    """Parent/child share the same frozen clock + observation timestamps."""
    from app.md08_md06_observation import write_md06_host_observation_file

    db_path = _seed_subprocess_pilot_db(tmp_path)
    facts = synthetic_quiet_facts(clock, kr_timer_enabled=True, us_timer_enabled=True)
    write_md06_host_observation_file(
        md06 / "md06-host-observation.json",
        kr=facts[0], us=facts[1], written_at=clock,
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    env[ENV_ENABLED] = "yes"
    env[ENV_ALLOW_NEW_TOKEN] = "yes"
    env[ENV_SYNTHETIC_INTEGRATION] = "yes"
    env[ENV_SYNTHETIC_SQLITE] = str(db_path)
    env[ENV_SYNTHETIC_WALL_CLOCK] = clock.isoformat()
    env.pop(ENV_OPS_LIVE_HTTPS, None)
    env[ENV_OWNER_APPROVAL_ID] = APPROVAL.approval_id
    return env


def _run_cli(args: list[str], *, env: dict[str, str], md06: Path, md08: Path):
    return __import__("subprocess").run(
        [
            sys.executable, "-m", "app.md08_collector_cli", *args,
            "--md06-dir", str(md06),
            "--progress-dir", str(md08),
        ],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_subprocess_cli_supervisor_worker_synthetic_collect(tmp_path: Path, monkeypatch):
    """Real CLI subprocess: collect-window --isolated → FD seal → worker → C1/C2.

    Parent observation write and child controller/provider share QUIET via
    ENV_SYNTHETIC_WALL_CLOCK so Hosted CI cannot fail on wall-clock MD06 windows.
    """
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    env = _subprocess_synth_env(tmp_path, md06, md08, clock=QUIET)

    create = _run_cli(
        [
            "plan-create",
            "--approval-id", APPROVAL.approval_id,
            "--confirm-owner-command",
            "--target-end", "2026-12-01",
        ],
        env=env, md06=md06, md08=md08,
    )
    assert create.returncode == 0, create.stdout + create.stderr
    assert "DURABLE=yes" in create.stdout

    start = _run_cli(
        [
            "start",
            "--approval-id", APPROVAL.approval_id,
            "--confirm-owner-command",
            "--isolated",
            "--hard-timeout-seconds", "30",
        ],
        env=env, md06=md06, md08=md08,
    )
    assert start.returncode == 0, start.stdout + start.stderr

    collect = _run_cli(
        [
            "collect-window",
            "--approval-id", APPROVAL.approval_id,
            "--confirm-owner-command",
            "--isolated",
            "--hard-timeout-seconds", "30",
            "--instrument", KR_KEY,
        ],
        env=env, md06=md06, md08=md08,
    )
    assert collect.returncode == 0, collect.stdout + collect.stderr
    assert "EMPTY_ADVANCED_UNVERIFIED" in collect.stdout
    assert "SYNTHETIC=yes" in collect.stdout
    # No live KIS hostname attempts — synthetic only.
    assert "openapi.koreainvestment.com" not in (collect.stdout + collect.stderr)


def test_subprocess_cli_synthetic_collect_blocked_when_md06_window_open(tmp_path: Path):
    """Subprocess inherits MD06-open frozen clock → fail closed (not skip)."""
    md06, md08 = _private_dirs(tmp_path)
    _write_schedule(md06)
    env = _subprocess_synth_env(tmp_path, md06, md08, clock=MD06_OPEN)

    create = _run_cli(
        [
            "plan-create",
            "--approval-id", APPROVAL.approval_id,
            "--confirm-owner-command",
            "--target-end", "2026-12-01",
        ],
        env=env, md06=md06, md08=md08,
    )
    assert create.returncode == 0, create.stdout + create.stderr

    start = _run_cli(
        [
            "start",
            "--approval-id", APPROVAL.approval_id,
            "--confirm-owner-command",
            "--isolated",
            "--hard-timeout-seconds", "30",
        ],
        env=env, md06=md06, md08=md08,
    )
    assert start.returncode == 0, start.stdout + start.stderr

    collect = _run_cli(
        [
            "collect-window",
            "--approval-id", APPROVAL.approval_id,
            "--confirm-owner-command",
            "--isolated",
            "--hard-timeout-seconds", "30",
            "--instrument", KR_KEY,
        ],
        env=env, md06=md06, md08=md08,
    )
    assert collect.returncode != 0
    assert "MD08_MD06_WINDOW_OPEN" in (collect.stdout + collect.stderr)


def test_cgroup_containment_not_claimed_in_cloud():
    from app.md08_process_isolation import (
        C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD,
        C3_MINIPC_CGROUP_PREFLIGHT_REQUIRED,
    )
    assert C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD is False
    assert C3_MINIPC_CGROUP_PREFLIGHT_REQUIRED is True


@pytest.mark.parametrize("bad_base", [
    "https://openapi.koreainvestment.com:94430",
    "https://openapi.koreainvestment.com:9443@other.invalid",
    "https://openapi.koreainvestment.com:9443/redirect",
])
def test_md08c5d2_exact_kis_endpoint_required(monkeypatch, bad_base):
    from app import md08_https_adapter as module
    monkeypatch.setattr(module, "KIS_BASE", bad_base)

    def forbidden_factory(*args, **kwargs):
        pytest.fail("invalid endpoint must not create a connection")

    adapter = Md08KisHttpsAdapter(
        outbound_enabled=True, connection_factory=forbidden_factory,
    )
    with pytest.raises(HttpsAdapterError, match="MD08_C3_HOSTNAME_INVALID"):
        adapter("POST", TOKEN_PATH, {}, body={
            "grant_type": "client_credentials", "appkey": "x", "appsecret": "y",
        })
    assert adapter.call_count == 0
