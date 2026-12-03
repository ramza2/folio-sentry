"""MD08C3: owner-gated long-history collector runtime (default OFF).

Wires C1 execution safety + C2 persistence + C3 process hard timeout + HTTPS
adapter + MD06 observation + DB instrument resolve. Ops activation requires
verified env flags AND separate owner approval — this module never auto-enables
live MiniPC collection. No trade signals/alerts. Safe status/codes only.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import os
from pathlib import Path
import stat
from typing import Callable, Literal, Mapping

from sqlalchemy.orm import Session

from app.kis_readonly import KisCredentials
from app.kis_shared_state import KisSharedState
from app.md08_execution_safety import (
    ENV_ALLOW_NEW_TOKEN,
    ENV_ENABLED,
    Md08ExecutionSafetyController,
    ScheduleProvider,
)
from app.md08_https_adapter import Md08KisHttpsAdapter
from app.md08_instrument_resolve import (
    assert_ops_resolver,
    assert_pilot_keys_only,
    make_session_factory_resolver,
)
from app.md08_long_history_collector import (
    C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED,
    C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED as C2_FLAG_C3,
    LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE,
    Md08LongHistoryCollector,
    WindowCollectionResult,
    live_activation_timeouts_ready,
    ops_live_https_authorized,
    require_transport_for_mode,
)
from app.md08_long_history_planner import (
    MD08C_CONTRACT,
    PilotApproval,
    plan_instrument,
    validate_pilot_approval,
)
from app.md08_md06_observation import (
    Md06RealtimeScheduleProvider,
    validate_shared_state_directory,
)
from app.md08_process_isolation import (
    C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED,
    DEFAULT_HARD_TIMEOUT_SECONDS,
    ProcessIsolationError,
    ProcessRunResult,
    assert_flock_not_released_while_worker_alive,
    python_module_argv,
    run_with_hard_timeout,
)
from app.md08_progress_store import JobRecord, Md08ProgressStore, instrument_key

POLICY_VERSION = "MD08C3_COLLECTOR_RUNTIME_V1"
ENV_OPS_LIVE_HTTPS = "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED"
ENV_OWNER_APPROVAL_ID = "FOLIOSENTRY_MD08_OWNER_APPROVAL_ID"
ENV_HARD_TIMEOUT = "FOLIOSENTRY_MD08_PROCESS_HARD_TIMEOUT_SECONDS"
PILOT_SCOPE: Literal["PILOT_1Y_005930_AAPL"] = "PILOT_1Y_005930_AAPL"
ENABLED_VALUE = "yes"


class RuntimeErrorCode(RuntimeError):
    """Fixed error code only."""


@dataclass(frozen=True, slots=True)
class RuntimeStatus:
    enabled: bool
    ops_live_authorized: bool
    c2_timeout: bool
    c3_hard_timeout: bool
    timeouts_ready: bool
    job_state: str | None
    approval_id: str | None
    instrument_states: Mapping[str, str]
    pause_reason: str | None
    reference_only: Literal[True] = True
    trade_signal: None = None
    alert_allowed: Literal[False] = False


def _env_yes(name: str) -> bool:
    return os.environ.get(name, "no").strip().lower() == ENABLED_VALUE


def verify_runtime_gates(
    *,
    approval: PilotApproval | None = None,
    require_ops_live: bool = False,
) -> None:
    """Wire gates to real env/approval conditions — not constants alone."""
    if LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE:
        raise RuntimeErrorCode("MD08_C3_CONSTANTS_ALONE_FORBIDDEN")
    if not C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED:
        raise RuntimeErrorCode("MD08_C3_C2_TIMEOUT_MISSING")
    if not C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED or not C2_FLAG_C3:
        raise RuntimeErrorCode("MD08_C3_HARD_TIMEOUT_MISSING")
    if not _env_yes(ENV_ENABLED):
        raise RuntimeErrorCode("MD08_C3_DISABLED")
    if require_ops_live:
        if not ops_live_https_authorized():
            raise RuntimeErrorCode("MD08_C3_OPS_LIVE_NOT_AUTHORIZED")
        env_approval = os.environ.get(ENV_OWNER_APPROVAL_ID, "").strip()
        if not env_approval:
            raise RuntimeErrorCode("MD08_C3_OWNER_APPROVAL_MISSING")
        if approval is not None and env_approval != approval.approval_id:
            raise RuntimeErrorCode("MD08_C3_OWNER_APPROVAL_MISMATCH")
        if approval is not None:
            validate_pilot_approval(approval)
            if approval.scope != PILOT_SCOPE or approval.approved_depth != "1Y":
                raise RuntimeErrorCode("MD08_C3_APPROVAL_SCOPE_INVALID")


def require_private_progress_dir(directory: Path) -> Path:
    if not directory.is_absolute():
        raise RuntimeErrorCode("MD08_C3_PROGRESS_PATH_NOT_ABSOLUTE")
    try:
        info = directory.lstat()
    except OSError as exc:
        raise RuntimeErrorCode("MD08_C3_PROGRESS_PATH_MISSING") from exc
    if stat.S_ISLNK(info.st_mode) or not (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o700
    ):
        raise RuntimeErrorCode("MD08_C3_PROGRESS_PERMS_INVALID")
    return directory


def build_pilot_approval(approval_id: str) -> PilotApproval:
    if not isinstance(approval_id, str) or not approval_id or len(approval_id) > 128:
        raise RuntimeErrorCode("MD08_C3_APPROVAL_ID_INVALID")
    if approval_id.strip() != approval_id or any(ch.isspace() for ch in approval_id):
        raise RuntimeErrorCode("MD08_C3_APPROVAL_ID_INVALID")
    approval = PilotApproval(
        scope=PILOT_SCOPE,
        approval_id=approval_id,
        approved_depth="1Y",
        approved_instruments=(("KR", "005930"), ("US", "AAPL")),
    )
    validate_pilot_approval(approval)
    return approval


def plan_pilot_job(
    progress: Md08ProgressStore,
    *,
    approval: PilotApproval,
    target_end: date,
) -> JobRecord:
    """Create durable job plans for the fixed pilot — no HTTP."""
    validate_pilot_approval(approval)
    if approval.scope != PILOT_SCOPE:
        raise RuntimeErrorCode("MD08_C3_APPROVAL_SCOPE_INVALID")
    plans = (
        plan_instrument("KR", "005930", target_end=target_end, depth="1Y", approval=approval),
        plan_instrument("US", "AAPL", target_end=target_end, depth="1Y", approval=approval),
    )
    assert_pilot_keys_only(tuple(instrument_key(p.market, p.symbol) for p in plans))
    return progress.create_job(approval=approval, plans=plans)


@dataclass
class OpsCollectorBundle:
    """Fully wired ops bundle. FakeStore / synthetic transport injection forbidden."""

    controller: Md08ExecutionSafetyController
    collector: Md08LongHistoryCollector
    progress: Md08ProgressStore
    shared: KisSharedState
    schedule_provider: ScheduleProvider
    approval: PilotApproval
    transport: Md08KisHttpsAdapter
    session_factory: Callable[[], Session]
    md06_dir: Path
    progress_dir: Path

    def status(self) -> RuntimeStatus:
        try:
            job = self.progress.load_job()
            state = self.progress.load_state()
            instruments = {k: v.state for k, v in state.instruments.items()}
            return RuntimeStatus(
                enabled=_env_yes(ENV_ENABLED),
                ops_live_authorized=ops_live_https_authorized(),
                c2_timeout=C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED,
                c3_hard_timeout=C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED,
                timeouts_ready=live_activation_timeouts_ready(),
                job_state=job.state,
                approval_id=job.approval_id,
                instrument_states=instruments,
                pause_reason=job.pause_reason,
            )
        except Exception:
            return RuntimeStatus(
                enabled=_env_yes(ENV_ENABLED),
                ops_live_authorized=ops_live_https_authorized(),
                c2_timeout=C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED,
                c3_hard_timeout=C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED,
                timeouts_ready=live_activation_timeouts_ready(),
                job_state=None,
                approval_id=None,
                instrument_states={},
                pause_reason=None,
            )


def build_ops_bundle(
    *,
    md06_dir: Path,
    progress_dir: Path,
    session_factory: Callable[[], Session],
    approval: PilotApproval,
    credentials: KisCredentials | None = None,
    allow_new_token: bool | None = None,
    outbound_https: bool = False,
    schedule_provider: ScheduleProvider | None = None,
    self_holds_lock: Callable[[], bool] | None = None,
) -> OpsCollectorBundle:
    """Construct the ops path. Rejects FakeStore and arbitrary transport injection."""
    validate_shared_state_directory(md06_dir)
    require_private_progress_dir(progress_dir)
    validate_pilot_approval(approval)
    if approval.scope != PILOT_SCOPE or approval.approved_depth != "1Y":
        raise RuntimeErrorCode("MD08_C3_APPROVAL_SCOPE_INVALID")

    shared = KisSharedState(md06_dir)
    progress = Md08ProgressStore(progress_dir)
    enabled = _env_yes(ENV_ENABLED)
    token_flag = (
        _env_yes(ENV_ALLOW_NEW_TOKEN) if allow_new_token is None else bool(allow_new_token)
    )
    controller = Md08ExecutionSafetyController(
        md06_state_dir=md06_dir,
        progress_store=progress,
        shared_state=shared,
        approval=approval,
        enabled=enabled,
        allow_new_token=token_flag,
    )
    holds = self_holds_lock or (
        lambda: getattr(controller, "_owner_thread_id", None) is not None
    )
    provider = schedule_provider or Md06RealtimeScheduleProvider(
        md06_dir, self_holds_lock=holds,
    )
    resolver = make_session_factory_resolver(session_factory)
    assert_ops_resolver(resolver)

    # Ops path: session_factory only — no FakeStore persist_batch injection.
    collector = Md08LongHistoryCollector(
        controller=controller,
        progress_store=progress,
        resolve_instrument=resolver,
        approval=approval,
        session_factory=session_factory,
        enabled=enabled,
        ops_path=True,
    )
    live_ok = ops_live_https_authorized() and outbound_https
    transport = Md08KisHttpsAdapter(outbound_enabled=live_ok)
    # credentials reserved for future collect; unused when live blocked.
    _ = credentials
    assert MD08C_CONTRACT.c3_process_hard_timeout_implemented is True
    return OpsCollectorBundle(
        controller=controller,
        collector=collector,
        progress=progress,
        shared=shared,
        schedule_provider=provider,
        approval=approval,
        transport=transport,
        session_factory=session_factory,
        md06_dir=md06_dir,
        progress_dir=progress_dir,
    )


def collect_one_window_ops(
    bundle: OpsCollectorBundle,
    key: str,
    *,
    credentials: KisCredentials,
) -> WindowCollectionResult:
    """Single-window collect under execution lock. Requires ops live auth."""
    verify_runtime_gates(approval=bundle.approval, require_ops_live=True)
    require_transport_for_mode(bundle.transport, live=True)
    with bundle.controller.execution_lock():
        return bundle.collector.collect_current_window(
            key,
            credentials=credentials,
            transport=bundle.transport,
            schedule_provider=bundle.schedule_provider,
            live_enabled=True,
        )


def run_isolated_worker(
    argv: list[str],
    *,
    hard_timeout_seconds: float | None = None,
    env: Mapping[str, str] | None = None,
) -> ProcessRunResult:
    """Parent entry: hard-timeout isolate a collector worker subprocess."""
    if hard_timeout_seconds is None:
        raw = os.environ.get(ENV_HARD_TIMEOUT, "").strip()
        hard_timeout_seconds = (
            float(raw) if raw else DEFAULT_HARD_TIMEOUT_SECONDS
        )
    try:
        result = run_with_hard_timeout(
            argv,
            hard_timeout_seconds=hard_timeout_seconds,
            env=env,
        )
    except ProcessIsolationError as exc:
        # Parent must treat alive workers as fatal — do not pretend flock is free.
        assert_flock_not_released_while_worker_alive(
            worker_alive=True, flock_release_attempted=True,
        )
        raise RuntimeErrorCode(str(exc)) from exc
    if result.timed_out and not result.child_exited:
        assert_flock_not_released_while_worker_alive(
            worker_alive=True, flock_release_attempted=True,
        )
        raise RuntimeErrorCode("MD08_C3_CANCEL_UNRESPONSIVE_WORKER_ALIVE")
    return result


def worker_argv_for_command(command: str, *args: str) -> list[str]:
    return python_module_argv("app.md08_collector_cli", command, *args)


def safe_status_line(status: RuntimeStatus) -> str:
    """Counts/state only — never tokens, bodies, OHLCV."""
    parts = [
        f"MD08C3_STATUS={status.job_state or 'NONE'}",
        f"ENABLED={'yes' if status.enabled else 'no'}",
        f"OPS_LIVE={'yes' if status.ops_live_authorized else 'no'}",
        f"C2={1 if status.c2_timeout else 0}",
        f"C3={1 if status.c3_hard_timeout else 0}",
        f"READY={'yes' if status.timeouts_ready else 'no'}",
    ]
    if status.pause_reason:
        parts.append(f"PAUSE={status.pause_reason}")
    for key in sorted(status.instrument_states):
        parts.append(f"{key}={status.instrument_states[key]}")
    return " ".join(parts)


__all__ = (
    "ENV_HARD_TIMEOUT",
    "ENV_OPS_LIVE_HTTPS",
    "ENV_OWNER_APPROVAL_ID",
    "PILOT_SCOPE",
    "POLICY_VERSION",
    "OpsCollectorBundle",
    "RuntimeErrorCode",
    "RuntimeStatus",
    "build_ops_bundle",
    "build_pilot_approval",
    "collect_one_window_ops",
    "plan_pilot_job",
    "require_private_progress_dir",
    "run_isolated_worker",
    "safe_status_line",
    "verify_runtime_gates",
    "worker_argv_for_command",
)
