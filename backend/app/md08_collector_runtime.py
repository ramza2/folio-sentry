"""MD08C3: owner-gated long-history collector runtime (default OFF).

Live collect runs **only** through the verified supervisor → isolated worker
path. Direct ``collect_one_window_ops`` without a supervisor permit is rejected.
Hard timeouts are clamped to MD06 headroom; env/boolean alone cannot bypass
process isolation. No trade signals/alerts. Safe status/codes only.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import os
from pathlib import Path
import secrets
import stat
from typing import Callable, Literal, Mapping, Sequence

from sqlalchemy.orm import Session

from app.kis_readonly import KisCredentials
from app.kis_shared_state import KisSharedState
from app.md08_execution_safety import (
    ENV_ALLOW_NEW_TOKEN,
    ENV_ENABLED,
    MD06_HEADROOM_SECONDS,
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
    InstrumentPlan,
    PilotApproval,
    plan_instrument,
    validate_pilot_approval,
)
from app.md08_md06_observation import (
    Md06RealtimeScheduleProvider,
    count_active_tracked_targets,
    validate_shared_state_directory,
)
from app.md08_process_isolation import (
    C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED,
    DEFAULT_HARD_TIMEOUT_SECONDS,
    MAX_HARD_TIMEOUT_SECONDS,
    ProcessIsolationError,
    ProcessRunResult,
    assert_flock_not_released_while_worker_alive,
    clamp_hard_timeout_seconds,
    python_module_argv,
    run_with_hard_timeout,
)
from app.md08_progress_store import JobRecord, Md08ProgressStore, instrument_key
from app.md08_supervisor_channel import (
    ENV_SUPERVISOR_FD,
    SealedSupervisorChannel,
    SupervisorChannelError,
    SupervisorPermit,
    require_fd_adopted_permit,
    seal_supervisor_permit,
)

POLICY_VERSION = "MD08C3_COLLECTOR_RUNTIME_V3"
ENV_OPS_LIVE_HTTPS = "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED"
ENV_OWNER_APPROVAL_ID = "FOLIOSENTRY_MD08_OWNER_APPROVAL_ID"
ENV_HARD_TIMEOUT = "FOLIOSENTRY_MD08_PROCESS_HARD_TIMEOUT_SECONDS"
ENV_SUPERVISOR_PERMIT = "FOLIOSENTRY_MD08_C3_SUPERVISOR_PERMIT"  # diagnostic only
ENV_SYNTHETIC_INTEGRATION = "FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION"
ENV_SYNTHETIC_SQLITE = "FOLIOSENTRY_MD08_C3_SYNTHETIC_SQLITE_PATH"
# Test-only frozen wall clock (ISO-8601 aware). Honored only when
# ENV_SYNTHETIC_INTEGRATION=yes. Production/default path ignores this env.
ENV_SYNTHETIC_WALL_CLOCK = "FOLIOSENTRY_MD08_C3_SYNTHETIC_WALL_CLOCK"
PILOT_SCOPE: Literal["PILOT_1Y_005930_AAPL"] = "PILOT_1Y_005930_AAPL"
ENABLED_VALUE = "yes"
assert MAX_HARD_TIMEOUT_SECONDS < MD06_HEADROOM_SECONDS


class RuntimeErrorCode(RuntimeError):
    """Fixed error code only."""


def resolve_ops_wall_clock(
    *,
    clock: Callable[[], datetime] | None = None,
    environ: Mapping[str, str] | None = None,
) -> Callable[[], datetime] | None:
    """Resolve optional wall clock for MD06 window recomputation.

    Explicit ``clock`` always wins. Otherwise a frozen clock is read from
    ``ENV_SYNTHETIC_WALL_CLOCK`` **only** when ``ENV_SYNTHETIC_INTEGRATION=yes``.
    Without synthetic integration the env is ignored (production default).
    """
    if clock is not None:
        return clock
    env = environ if environ is not None else os.environ
    if env.get(ENV_SYNTHETIC_INTEGRATION, "").strip().lower() != "yes":
        return None
    raw = env.get(ENV_SYNTHETIC_WALL_CLOCK, "").strip()
    if not raw:
        return None
    try:
        frozen = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise RuntimeErrorCode("MD08_C3_SYNTHETIC_WALL_CLOCK_INVALID") from exc
    if frozen.tzinfo is None or frozen.utcoffset() is None:
        raise RuntimeErrorCode("MD08_C3_SYNTHETIC_WALL_CLOCK_INVALID")
    return lambda: frozen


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


@dataclass(frozen=True, slots=True)
class PlanPreview:
    """Read-only plan preview — does not create durable job state."""

    approval_id: str
    scope: str
    target_end: date
    instrument_keys: tuple[str, ...]
    window_counts: Mapping[str, int]
    durable_job_created: Literal[False] = False


def _env_yes(name: str) -> bool:
    return os.environ.get(name, "no").strip().lower() == ENABLED_VALUE


def verify_runtime_gates(
    *,
    approval: PilotApproval | None = None,
    require_ops_live: bool = False,
) -> None:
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


def preview_pilot_plan(
    *,
    approval: PilotApproval,
    target_end: date,
) -> PlanPreview:
    """Read-only window planning — no durable progress write."""
    validate_pilot_approval(approval)
    if approval.scope != PILOT_SCOPE:
        raise RuntimeErrorCode("MD08_C3_APPROVAL_SCOPE_INVALID")
    plans = (
        plan_instrument("KR", "005930", target_end=target_end, depth="1Y", approval=approval),
        plan_instrument("US", "AAPL", target_end=target_end, depth="1Y", approval=approval),
    )
    keys = tuple(instrument_key(p.market, p.symbol) for p in plans)
    assert_pilot_keys_only(keys)
    return PlanPreview(
        approval_id=approval.approval_id,
        scope=approval.scope,
        target_end=target_end,
        instrument_keys=keys,
        window_counts={instrument_key(p.market, p.symbol): len(p.windows) for p in plans},
    )


def create_pilot_job(
    progress: Md08ProgressStore,
    *,
    approval: PilotApproval,
    target_end: date,
) -> JobRecord:
    """Mutating durable job creation — requires caller approval confirm."""
    preview = preview_pilot_plan(approval=approval, target_end=target_end)
    plans = (
        plan_instrument("KR", "005930", target_end=target_end, depth="1Y", approval=approval),
        plan_instrument("US", "AAPL", target_end=target_end, depth="1Y", approval=approval),
    )
    job = progress.create_job(approval=approval, plans=plans)
    if job.approval_id != preview.approval_id or job.approval_scope != preview.scope:
        raise RuntimeErrorCode("MD08_C3_JOB_APPROVAL_MISMATCH")
    if tuple(sorted(job.instrument_keys)) != tuple(sorted(preview.instrument_keys)):
        raise RuntimeErrorCode("MD08_C3_JOB_INSTRUMENT_MISMATCH")
    return job


# Back-compat alias used by earlier tests — mutating.
def plan_pilot_job(
    progress: Md08ProgressStore,
    *,
    approval: PilotApproval,
    target_end: date,
) -> JobRecord:
    return create_pilot_job(progress, approval=approval, target_end=target_end)


def mint_supervisor_permit(
    *,
    approval: PilotApproval,
    allow_synthetic: bool = False,
) -> SupervisorPermit:
    """Mint an unsealed permit value (must be sealed into an FD before use)."""
    validate_pilot_approval(approval)
    if allow_synthetic and not _env_yes(ENV_SYNTHETIC_INTEGRATION):
        raise RuntimeErrorCode("MD08_C3_SYNTHETIC_INTEGRATION_DISABLED")
    if allow_synthetic and ops_live_https_authorized():
        raise RuntimeErrorCode("MD08_C3_SYNTHETIC_LIVE_MIX_FORBIDDEN")
    return SupervisorPermit(
        token=secrets.token_hex(16),
        approval_id=approval.approval_id,
        allow_synthetic=bool(allow_synthetic),
        fd_adopted=False,
    )


def seal_supervisor_channel(
    *,
    approval: PilotApproval,
    allow_synthetic: bool = False,
) -> SealedSupervisorChannel:
    """Supervisor-only: mint + seal permit into an inherited pipe FD."""
    permit = mint_supervisor_permit(approval=approval, allow_synthetic=allow_synthetic)
    try:
        return seal_supervisor_permit(permit)
    except SupervisorChannelError as exc:
        raise RuntimeErrorCode(str(exc)) from exc


def require_supervisor_permit(
    permit: SupervisorPermit | None,
    *,
    approval: PilotApproval,
) -> SupervisorPermit:
    """FD-adopted permit only — env token length is never sufficient."""
    try:
        return require_fd_adopted_permit(permit, approval_id=approval.approval_id)
    except SupervisorChannelError as exc:
        raise RuntimeErrorCode(str(exc)) from exc


@dataclass
class OpsCollectorBundle:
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
    md06_schedule_dir: Path | None = None,
    require_split_roots: bool = False,
    self_holds_lock: Callable[[], bool] | None = None,
    clock: Callable[[], datetime] | None = None,
    expected_snapshot_digest: str | None = None,
    restricted_ci_persistence: bool = False,
) -> OpsCollectorBundle:
    validate_shared_state_directory(md06_dir)
    require_private_progress_dir(progress_dir)
    validate_pilot_approval(approval)
    if approval.scope != PILOT_SCOPE or approval.approved_depth != "1Y":
        raise RuntimeErrorCode("MD08_C3_APPROVAL_SCOPE_INVALID")

    wall = resolve_ops_wall_clock(clock=clock)
    shared = KisSharedState(md06_dir)
    progress = (
        Md08ProgressStore(progress_dir, clock=wall)
        if wall is not None
        else Md08ProgressStore(progress_dir)
    )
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
        clock=wall,
    )
    holds = self_holds_lock or (
        lambda: getattr(controller, "_owner_thread_id", None) is not None
    )
    if expected_snapshot_digest is not None and schedule_provider is not None:
        raise RuntimeErrorCode("MD08_C5B_BOUND_PROVIDER_OVERRIDE")
    provider = schedule_provider or Md06RealtimeScheduleProvider(
        md06_dir,
        schedule_directory=md06_schedule_dir,
        require_split_roots=require_split_roots,
        self_holds_lock=holds,
        active_target_counts=lambda: count_active_tracked_targets(session_factory),
        now=wall,
        expected_snapshot_digest=expected_snapshot_digest,
    )
    resolver = make_session_factory_resolver(session_factory)
    assert_ops_resolver(resolver)

    collector = Md08LongHistoryCollector(
        controller=controller,
        progress_store=progress,
        resolve_instrument=resolver,
        approval=approval,
        session_factory=session_factory,
        enabled=enabled,
        ops_path=True,
        restricted_ci_persistence=restricted_ci_persistence,
    )
    live_ok = ops_live_https_authorized() and outbound_https
    transport = Md08KisHttpsAdapter(outbound_enabled=live_ok)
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
    supervisor_permit: SupervisorPermit | None = None,
    transport=None,
) -> WindowCollectionResult:
    """Single-window collect — **supervisor permit required** (no direct bypass)."""
    permit = require_supervisor_permit(supervisor_permit, approval=bundle.approval)
    # Verify job/approval/window identity before any HTTP.
    job = bundle.progress.load_job()
    if job.approval_id != bundle.approval.approval_id:
        raise RuntimeErrorCode("MD08_C3_JOB_APPROVAL_MISMATCH")
    if job.approval_scope != PILOT_SCOPE or job.target_depth != "1Y":
        raise RuntimeErrorCode("MD08_C3_APPROVAL_SCOPE_INVALID")
    window = bundle.progress.current_window(key)
    if window is None:
        raise RuntimeErrorCode("MD08_C3_NO_CURRENT_WINDOW")

    if permit.allow_synthetic:
        if not _env_yes(ENV_SYNTHETIC_INTEGRATION):
            raise RuntimeErrorCode("MD08_C3_SYNTHETIC_INTEGRATION_DISABLED")
        if ops_live_https_authorized():
            raise RuntimeErrorCode("MD08_C3_SYNTHETIC_LIVE_MIX_FORBIDDEN")
        if transport is None:
            raise RuntimeErrorCode("MD08_C3_SYNTHETIC_TRANSPORT_REQUIRED")
        require_transport_for_mode(transport, live=False)
        verify_runtime_gates(approval=bundle.approval, require_ops_live=False)
        with bundle.controller.execution_lock():
            return bundle.collector.collect_current_window(
                key,
                credentials=credentials,
                transport=transport,
                schedule_provider=bundle.schedule_provider,
                live_enabled=True,
            )

    verify_runtime_gates(approval=bundle.approval, require_ops_live=True)
    live_transport = transport if transport is not None else bundle.transport
    require_transport_for_mode(live_transport, live=True)
    with bundle.controller.execution_lock():
        return bundle.collector.collect_current_window(
            key,
            credentials=credentials,
            transport=live_transport,
            schedule_provider=bundle.schedule_provider,
            live_enabled=True,
        )


def resolve_hard_timeout_seconds(requested: float | None) -> float:
    if requested is None:
        raw = os.environ.get(ENV_HARD_TIMEOUT, "").strip()
        requested = float(raw) if raw else DEFAULT_HARD_TIMEOUT_SECONDS
    return clamp_hard_timeout_seconds(float(requested))


def merge_isolated_env(
    base: Mapping[str, str],
    *,
    approval: PilotApproval,
    channel: SealedSupervisorChannel,
) -> dict[str, str]:
    """Build child env; FD number authenticates — token env is diagnostic only."""
    env = dict(base)
    existing = env.get(ENV_OWNER_APPROVAL_ID, "").strip()
    if existing and existing != approval.approval_id:
        raise RuntimeErrorCode("MD08_C3_ISOLATED_APPROVAL_ENV_CONFLICT")
    if not existing:
        env[ENV_OWNER_APPROVAL_ID] = approval.approval_id
    # Diagnostic mirror only — workers must adopt via ENV_SUPERVISOR_FD.
    env[ENV_SUPERVISOR_PERMIT] = channel.permit.token
    env[ENV_SUPERVISOR_FD] = str(channel.read_fd)
    if channel.permit.allow_synthetic:
        env[ENV_SYNTHETIC_INTEGRATION] = "yes"
    return env


def run_isolated_worker(
    argv: Sequence[str],
    *,
    hard_timeout_seconds: float | None = None,
    env: Mapping[str, str] | None = None,
    pass_fds: Sequence[int] = (),
) -> ProcessRunResult:
    """Parent supervisor: hard-timeout isolate a collector worker subprocess."""
    timeout = resolve_hard_timeout_seconds(hard_timeout_seconds)
    try:
        result = run_with_hard_timeout(
            argv,
            hard_timeout_seconds=timeout,
            env=env,
            pass_fds=pass_fds,
            require_pdeathsig=True,
        )
    except ProcessIsolationError as exc:
        assert_flock_not_released_while_worker_alive(
            worker_alive=True, flock_release_attempted=True,
        )
        raise RuntimeErrorCode(str(exc)) from exc
    if result.timed_out and not result.child_exited:
        assert_flock_not_released_while_worker_alive(
            worker_alive=True, flock_release_attempted=True,
        )
        raise RuntimeErrorCode("MD08_C3_CANCEL_UNRESPONSIVE_WORKER_ALIVE")
    if not result.process_group_exited:
        raise RuntimeErrorCode("MD08_C3_PROCESS_GROUP_STILL_ALIVE")
    return result


def adopt_sealed_permit_in_process(
    channel: SealedSupervisorChannel,
    *,
    approval: PilotApproval,
) -> SupervisorPermit:
    """Test/harness helper: adopt from a sealed channel in the same process."""
    os.environ[ENV_SUPERVISOR_FD] = str(channel.read_fd)
    try:
        return require_supervisor_permit(None, approval=approval)
    finally:
        os.environ.pop(ENV_SUPERVISOR_FD, None)


def worker_argv_for_command(command: str, *args: str) -> list[str]:
    return python_module_argv("app.md08_collector_cli", command, *args)


def safe_status_line(status: RuntimeStatus) -> str:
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
    "ENV_SUPERVISOR_FD",
    "ENV_SUPERVISOR_PERMIT",
    "ENV_SYNTHETIC_INTEGRATION",
    "ENV_SYNTHETIC_SQLITE",
    "ENV_SYNTHETIC_WALL_CLOCK",
    "PILOT_SCOPE",
    "POLICY_VERSION",
    "OpsCollectorBundle",
    "PlanPreview",
    "RuntimeErrorCode",
    "RuntimeStatus",
    "SealedSupervisorChannel",
    "SupervisorPermit",
    "adopt_sealed_permit_in_process",
    "build_ops_bundle",
    "build_pilot_approval",
    "collect_one_window_ops",
    "create_pilot_job",
    "merge_isolated_env",
    "mint_supervisor_permit",
    "plan_pilot_job",
    "preview_pilot_plan",
    "require_private_progress_dir",
    "require_supervisor_permit",
    "resolve_hard_timeout_seconds",
    "resolve_ops_wall_clock",
    "run_isolated_worker",
    "safe_status_line",
    "seal_supervisor_channel",
    "verify_runtime_gates",
    "worker_argv_for_command",
)
