"""MD08C1: long-history execution safety controller (default OFF).

Lock order (never invert): schedule inspect → md06-collector.lock →
md08 progress flock (held) → KisSharedState flock (call_quote + critical gate).

Authoritative MD08 cap/reservation/schedule/token/approval/attempt checks run
inside the KIS flock via HttpCriticalGate immediately before token POST and
quote GET. inspect_http_preflight is advisory only.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import fcntl
import os
from pathlib import Path
import stat
import threading
import time
from typing import Callable, Iterator, Literal, Mapping

from app.kis_readonly import (
    KR_DAILY_PATH,
    US_DAILY_PATH,
    KisCredentials,
    Transport,
)
from app.kis_shared_state import (
    EXPECTED_TR,
    HttpCriticalSnapshot,
    HttpPreflight,
    KisSharedState,
    KisSharedStateError,
    MIN_QUOTE_GAP,
    MIN_TOKEN_ISSUE_GAP,
    TOKEN_ISSUE_GAP_ACTIVE,
    TOKEN_ISSUABLE,
    TOKEN_USABLE,
)
from app.market_data import InstrumentIdentity
from app.md08_long_history_planner import (
    AUTO_REQUEST_CAP,
    MANUAL_REQUEST_CAP,
    MD08_SPEND_CAP,
    MD08C_CONTRACT,
    BudgetLedgerInput,
    BudgetReservation,
    CalendarWindow,
    Md06ScheduleInput,
    PilotApproval,
    allow_md08_for_market,
    md06_collection_window_open,
    reserve_md08_budget,
    validate_pilot_approval,
)
from app.md08_progress_store import (
    MAX_HTTP_WINDOW_REPLAYS,
    STORE_POLICY_VERSION,
    JobRecord,
    Md08ProgressStore,
    ProgressStoreError,
    WAIT_PAUSE_REASONS,
    instrument_key,
)

POLICY_VERSION = "MD08C1_EXEC_SAFETY_V1"
ENV_ENABLED = "FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED"
ENV_ALLOW_NEW_TOKEN = "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED"
ENABLED_VALUE = "yes"
MD06_COLLECTOR_LOCK = "md06-collector.lock"
DEFAULT_LOCK_TIMEOUT_SECONDS = 2.0
DEFAULT_LOCK_POLL_SECONDS = 0.05
DEFAULT_MAX_WINDOWS_PER_SLICE = 1
DEFAULT_SLICE_WALL_SECONDS = 30.0
DEFAULT_TRANSPORT_TIMEOUT_SECONDS = 15.0
# Leave headroom before next MD06 window/timer before starting HTTP.
MD06_HEADROOM_SECONDS = 120.0
RAW_ONLY: Literal["RAW"] = "RAW"

ScheduleProvider = Callable[[], tuple[Md06ScheduleInput, Md06ScheduleInput]]

assert MD08C_CONTRACT.real_md06_mutual_exclusion_required is True
assert AUTO_REQUEST_CAP == MD08_SPEND_CAP == 40
assert MANUAL_REQUEST_CAP == 60
assert MIN_QUOTE_GAP == 1.25
assert MIN_TOKEN_ISSUE_GAP == 24 * 3600
assert MAX_HTTP_WINDOW_REPLAYS == 3
assert STORE_POLICY_VERSION == "MD08C1_PROGRESS_V1"


class ExecutionSafetyError(RuntimeError):
    """Fixed error code only; never OHLCV, secrets, or upstream bodies."""


@dataclass(frozen=True, slots=True)
class ExecutionGateDecision:
    allowed: bool
    reason_code: str | None
    budget: BudgetReservation | None
    enabled: bool
    planner_allow_is_not_execution_approval: Literal[True] = True
    lock_check_alone_insufficient: Literal[True] = True
    preflight_is_advisory_only: Literal[True] = True


@dataclass(frozen=True, slots=True)
class SliceBudget:
    max_windows: int
    spendable_slots: int
    windows_authorized: int
    wall_deadline: datetime
    transport_timeout_seconds: float


@dataclass(frozen=True, slots=True)
class BoundDailyRequest:
    """Canonical KR/US RAW daily request derived from approval + current window."""

    key: str
    market: Literal["KR", "US"]
    symbol: str
    exchange_mic: str
    window: CalendarWindow
    path: str
    tr_id: str
    params: Mapping[str, str]
    price_basis: Literal["RAW"] = "RAW"


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "no").strip().lower() == ENABLED_VALUE


def _private(info, kind, mode) -> bool:
    return (
        kind(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == mode
    )


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ExecutionSafetyError("MD08_EXEC_INVALID_CLOCK")
    return now


def observe_md06_schedule(
    market: Literal["KR", "US"],
    now: datetime,
    *,
    timer_active: bool,
    collector_lock_held: bool,
    active_target_count: int,
    schedule_clarity: Literal["KNOWN", "UNCLEAR"] = "KNOWN",
    next_timer_fire_at: datetime | None = None,
) -> Md06ScheduleInput:
    """Build schedule input; window open is recomputed from TZ/DST-aware now."""
    _require_aware(now)
    if schedule_clarity == "UNCLEAR":
        return Md06ScheduleInput(
            market=market,
            in_collection_window=False,
            timer_active=timer_active,
            collector_lock_held=collector_lock_held,
            active_target_count=active_target_count,
            schedule_clarity="UNCLEAR",
            next_timer_fire_at=next_timer_fire_at,
        )
    return Md06ScheduleInput(
        market=market,
        in_collection_window=md06_collection_window_open(market, now),
        timer_active=timer_active,
        collector_lock_held=collector_lock_held,
        active_target_count=active_target_count,
        schedule_clarity="KNOWN",
        next_timer_fire_at=next_timer_fire_at,
    )


def bind_raw_daily_request(
    *,
    key: str,
    exchange_mic: str,
    window: CalendarWindow,
) -> BoundDailyRequest:
    """Build path/TR/params from identity + current window. Arbitrary params forbidden."""
    if ":" not in key:
        raise ExecutionSafetyError("MD08_EXEC_INSTRUMENT_IDENTITY_INVALID")
    market, symbol = key.split(":", 1)
    if instrument_key(market, symbol) != key:
        raise ExecutionSafetyError("MD08_EXEC_INSTRUMENT_IDENTITY_INVALID")
    if type(exchange_mic) is not str or not exchange_mic:
        raise ExecutionSafetyError("MD08_EXEC_C2_EXCHANGE_IDENTITY_REQUIRED")
    currency = "KRW" if market == "KR" else "USD"
    try:
        identity = InstrumentIdentity(market, exchange_mic, symbol, currency)
    except Exception as exc:
        raise ExecutionSafetyError("MD08_EXEC_C2_EXCHANGE_IDENTITY_REQUIRED") from exc
    if market == "KR":
        path = KR_DAILY_PATH
        tr_id = EXPECTED_TR[path]
        params = {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": identity.symbol,
            "FID_INPUT_DATE_1": window.start.strftime("%Y%m%d"),
            "FID_INPUT_DATE_2": window.end.strftime("%Y%m%d"),
            "FID_PERIOD_DIV_CODE": "D",
            "FID_ORG_ADJ_PRC": "1",  # RAW
        }
    else:
        path = US_DAILY_PATH
        tr_id = EXPECTED_TR[path]
        params = {
            "AUTH": "",
            "EXCD": identity.kis_exchange_code,
            "SYMB": identity.symbol,
            "GUBN": "0",
            "BYMD": window.end.strftime("%Y%m%d"),
            "MODP": "0",  # RAW
        }
    return BoundDailyRequest(
        key=key,
        market=market,  # type: ignore[arg-type]
        symbol=symbol,
        exchange_mic=exchange_mic,
        window=window,
        path=path,
        tr_id=tr_id,
        params=params,
        price_basis="RAW",
    )


class _TimeoutTransport:
    """Pre-call monotonic deadline check only — NOT a mid-request hard timeout.

    This wrapper refuses to *start* a transport call after ``deadline``.
    It does **not** interrupt an in-flight HTTP body. Real live activation
    therefore requires MD08C2 finite transport timeouts and MD08C3 process
    hard timeout before any ops enablement.
    """

    def __init__(
        self, inner: Transport, *, deadline: float, clock: Callable[[], float],
        before_transport: Callable[[], None] | None = None,
    ):
        if type(deadline) not in (int, float) or deadline != deadline:  # NaN guard
            raise ExecutionSafetyError("MD08_EXEC_TRANSPORT_TIMEOUT_INVALID")
        if deadline == float("inf") or deadline == float("-inf"):
            raise ExecutionSafetyError("MD08_EXEC_TRANSPORT_TIMEOUT_INVALID")
        self._inner = inner
        self._deadline = float(deadline)
        self._clock = clock
        self._before_transport = before_transport

    def __call__(self, method, path, headers, params=None, body=None):
        if self._clock() > self._deadline:
            raise ExecutionSafetyError("MD08_EXEC_TRANSPORT_TIMEOUT")
        if self._before_transport is not None:
            self._before_transport()
        if self._clock() > self._deadline:
            raise ExecutionSafetyError("MD08_EXEC_TRANSPORT_TIMEOUT")
        return self._inner(method, path, headers, params=params, body=body)


# Live activation remains blocked until C2+C3 timeouts are both satisfied.
# MD08C2 implements finite in-flight transport timeout; C3 process hard timeout
# and ops wiring remain outstanding — C2 alone must not authorize live.
C2_FINITE_TRANSPORT_TIMEOUT_REQUIRED = True
C3_PROCESS_HARD_TIMEOUT_REQUIRED = True
LIVE_ACTIVATION_REQUIRES_C2_C3_TIMEOUTS = True
# C1 pre-call _TimeoutTransport is NOT an in-flight timeout PASS.
C1_PRECALL_TIMEOUT_IS_NOT_IN_FLIGHT_PASS = True


@contextmanager
def acquire_md06_collector_lock(
    directory: Path,
    *,
    timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    poll_seconds: float = DEFAULT_LOCK_POLL_SECONDS,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[None]:
    """Exclusive flock on md06-collector.lock. Never creates MD06 markers."""
    if not directory.is_absolute():
        raise ExecutionSafetyError("MD08_EXEC_STATE_DIR_UNSAFE")
    if not directory.exists() or not _private(directory.lstat(), stat.S_ISDIR, 0o700):
        raise ExecutionSafetyError("MD08_EXEC_STATE_DIR_UNSAFE")
    if type(timeout_seconds) not in (int, float) or timeout_seconds < 0:
        raise ExecutionSafetyError("MD08_EXEC_LOCK_TIMEOUT_INVALID")
    path = directory / MD06_COLLECTOR_LOCK
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    acquired = False
    try:
        if not _private(os.fstat(fd), stat.S_ISREG, 0o600):
            raise ExecutionSafetyError("MD08_EXEC_LOCK_UNSAFE")
        deadline = clock() + float(timeout_seconds)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if clock() >= deadline:
                    raise ExecutionSafetyError("MD08_EXEC_LOCK_TIMEOUT") from None
                sleeper(min(poll_seconds, max(deadline - clock(), 0)))
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


class Md08ExecutionSafetyController:
    """Default-OFF execution safety. No collector CLI/API wiring (C2/C3)."""

    def __init__(
        self,
        *,
        md06_state_dir: Path,
        progress_store: Md08ProgressStore,
        shared_state: KisSharedState,
        enabled: bool | None = None,
        allow_new_token: bool | None = None,
        approval: PilotApproval | None = None,
        clock: Callable[[], datetime] | None = None,
        lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
        max_windows_per_slice: int = DEFAULT_MAX_WINDOWS_PER_SLICE,
        slice_wall_seconds: float = DEFAULT_SLICE_WALL_SECONDS,
        transport_timeout_seconds: float = DEFAULT_TRANSPORT_TIMEOUT_SECONDS,
        request_cap: int = AUTO_REQUEST_CAP,
        sleeper: Callable[[float], None] = time.sleep,
        mono_clock: Callable[[], float] = time.monotonic,
    ):
        self._md06_dir = Path(md06_state_dir)
        self._store = progress_store
        self._shared = shared_state
        if self._shared.directory.resolve() != self._md06_dir.resolve():
            raise ExecutionSafetyError("MD08_EXEC_SHARED_PATH_MISMATCH")
        self._enabled = _env_flag(ENV_ENABLED) if enabled is None else bool(enabled)
        self._allow_new_token = (
            _env_flag(ENV_ALLOW_NEW_TOKEN) if allow_new_token is None else bool(allow_new_token)
        )
        self._approval = approval
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock_timeout = lock_timeout_seconds
        self._sleeper = sleeper
        self._mono = mono_clock
        if type(max_windows_per_slice) is not int or max_windows_per_slice < 1:
            raise ExecutionSafetyError("MD08_EXEC_SLICE_INVALID")
        self._max_windows = max_windows_per_slice
        if type(slice_wall_seconds) not in (int, float) or slice_wall_seconds <= 0:
            raise ExecutionSafetyError("MD08_EXEC_SLICE_INVALID")
        self._slice_wall = float(slice_wall_seconds)
        if type(transport_timeout_seconds) not in (int, float) or transport_timeout_seconds <= 0:
            raise ExecutionSafetyError("MD08_EXEC_TRANSPORT_TIMEOUT_INVALID")
        self._transport_timeout = float(transport_timeout_seconds)
        if request_cap not in (AUTO_REQUEST_CAP, MANUAL_REQUEST_CAP):
            raise ExecutionSafetyError("MD08_EXEC_REQUEST_CAP_INVALID")
        self._request_cap = request_cap
        self._owner_thread_id: int | None = None
        self._owner_token = 0
        self._windows_used = 0
        self._http_calls = 0
        self._slice_deadline: datetime | None = None
        self._slice_mono_deadline: float | None = None
        self._progress_lock_held = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def allow_new_token(self) -> bool:
        return self._allow_new_token

    @property
    def policy_version(self) -> str:
        return POLICY_VERSION

    def _now(self) -> datetime:
        return _require_aware(self._clock())

    def _require_enabled(self) -> None:
        if not self._enabled:
            raise ExecutionSafetyError("MD08_EXEC_DISABLED")

    def _require_owner(self) -> None:
        if self._owner_thread_id is None or self._owner_token == 0:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REQUIRED")
        if self._owner_thread_id != threading.get_ident():
            raise ExecutionSafetyError("MD08_EXEC_LOCK_OWNER_MISMATCH")

    def require_lock_owner(self) -> None:
        """Public ownership check for MD08C2 pre-persist revalidation."""
        self._require_owner()

    def _require_approval_match(self, job: JobRecord) -> None:
        if self._approval is None:
            raise ExecutionSafetyError("MD08_EXEC_APPROVAL_REQUIRED")
        validate_pilot_approval(self._approval)
        if job.approval_id != self._approval.approval_id:
            raise ExecutionSafetyError("MD08_EXEC_APPROVAL_MISMATCH")
        if job.approval_scope != self._approval.scope:
            raise ExecutionSafetyError("MD08_EXEC_APPROVAL_SCOPE_MUTATION_FORBIDDEN")
        if job.target_depth != "1Y" or self._approval.approved_depth != "1Y":
            raise ExecutionSafetyError("MD08_EXEC_APPROVAL_SCOPE_MUTATION_FORBIDDEN")
        expected = tuple(sorted(f"{m}:{s}" for m, s in self._approval.approved_instruments))
        if tuple(sorted(job.instrument_keys)) != expected:
            raise ExecutionSafetyError("MD08_EXEC_APPROVAL_SCOPE_MUTATION_FORBIDDEN")

    def _refresh_schedules(self, provider: ScheduleProvider) -> tuple[Md06ScheduleInput, Md06ScheduleInput]:
        try:
            pair = provider()
        except Exception as exc:
            raise ExecutionSafetyError("MD08_EXEC_SCHEDULE_PROVIDER_FAILED") from exc
        if type(pair) is not tuple or len(pair) != 2:
            raise ExecutionSafetyError("MD08_EXEC_SCHEDULE_INPUT_MISSING")
        kr, us = pair
        if not isinstance(kr, Md06ScheduleInput) or not isinstance(us, Md06ScheduleInput):
            raise ExecutionSafetyError("MD08_EXEC_SCHEDULE_INPUT_MISSING")
        if kr.market != "KR" or us.market != "US":
            raise ExecutionSafetyError("MD08_EXEC_SCHEDULE_INPUT_MISSING")
        now = self._now()
        # Recompute windows from clock; reject unclear.
        kr = observe_md06_schedule(
            "KR", now,
            timer_active=kr.timer_active,
            collector_lock_held=kr.collector_lock_held,
            active_target_count=kr.active_target_count,
            schedule_clarity=kr.schedule_clarity,
            next_timer_fire_at=kr.next_timer_fire_at,
        )
        us = observe_md06_schedule(
            "US", now,
            timer_active=us.timer_active,
            collector_lock_held=us.collector_lock_held,
            active_target_count=us.active_target_count,
            schedule_clarity=us.schedule_clarity,
            next_timer_fire_at=us.next_timer_fire_at,
        )
        return kr, us

    def _next_md06_pressure_at(
        self, kr: Md06ScheduleInput, us: Md06ScheduleInput,
    ) -> datetime | None:
        candidates: list[datetime] = []
        now = self._now()
        for sched in (kr, us):
            if sched.next_timer_fire_at is not None:
                candidates.append(_require_aware(sched.next_timer_fire_at))
            # Next market-local window start heuristic (Tue–Sat 06:00).
            local_tz_name = "Asia/Seoul" if sched.market == "KR" else "America/New_York"
            from zoneinfo import ZoneInfo
            local = now.astimezone(ZoneInfo(local_tz_name))
            day = local.date()
            for _ in range(8):
                probe = datetime(
                    day.year, day.month, day.day, 6, 0, 0, tzinfo=ZoneInfo(local_tz_name),
                )
                if probe > now and probe.weekday() in (1, 2, 3, 4, 5):
                    candidates.append(probe)
                    break
                day = day + timedelta(days=1)
        return min(candidates) if candidates else None

    def revalidate_dual_market(
        self,
        *,
        md06_kr: Md06ScheduleInput,
        md06_us: Md06ScheduleInput,
        used_requests_24h: int,
        token_usable_cached: bool,
        token_may_need_new_issue: bool,
    ) -> ExecutionGateDecision:
        self._require_enabled()
        now = self._now()
        kr = observe_md06_schedule(
            "KR", now,
            timer_active=md06_kr.timer_active,
            collector_lock_held=md06_kr.collector_lock_held,
            active_target_count=md06_kr.active_target_count,
            schedule_clarity=md06_kr.schedule_clarity,
            next_timer_fire_at=md06_kr.next_timer_fire_at,
        )
        us = observe_md06_schedule(
            "US", now,
            timer_active=md06_us.timer_active,
            collector_lock_held=md06_us.collector_lock_held,
            active_target_count=md06_us.active_target_count,
            schedule_clarity=md06_us.schedule_clarity,
            next_timer_fire_at=md06_us.next_timer_fire_at,
        )
        try:
            budget = reserve_md08_budget(
                BudgetLedgerInput(
                    used_requests_24h=used_requests_24h,
                    request_cap=self._request_cap,
                    md06_kr=kr,
                    md06_us=us,
                    token_may_need_new_issue=token_may_need_new_issue,
                    token_usable_cached=token_usable_cached,
                    token_new_issue_approved=self._allow_new_token,
                )
            )
        except Exception as exc:
            code = str(exc)
            if code == "MD08_MD06_SCHEDULE_UNCLEAR":
                return ExecutionGateDecision(
                    allowed=False, reason_code=code, budget=None, enabled=True,
                )
            raise ExecutionSafetyError(code) from exc
        for market, sched in (("KR", kr), ("US", us)):
            decision = allow_md08_for_market(
                market, now, schedule=sched, md06_kr=kr, md06_us=us, budget=budget,
            )
            if not decision.allowed:
                return ExecutionGateDecision(
                    allowed=False, reason_code=decision.reason_code, budget=budget, enabled=True,
                )
        pressure = self._next_md06_pressure_at(kr, us)
        if pressure is not None and (pressure - now).total_seconds() < MD06_HEADROOM_SECONDS:
            return ExecutionGateDecision(
                allowed=False,
                reason_code="MD08_MD06_HEADROOM_INSUFFICIENT",
                budget=budget,
                enabled=True,
            )
        if budget.spendable_for_md08 <= 0:
            return ExecutionGateDecision(
                allowed=False,
                reason_code=budget.pause_reason or "MD08_BUDGET_RESERVATION_SHORTFALL",
                budget=budget,
                enabled=True,
            )
        return ExecutionGateDecision(
            allowed=True, reason_code=None, budget=budget, enabled=True,
        )

    def bound_slice(self, budget: BudgetReservation) -> SliceBudget:
        if budget.spendable_for_md08 <= 0:
            raise ExecutionSafetyError("MD08_BUDGET_RESERVATION_SHORTFALL")
        authorized = min(self._max_windows, budget.spendable_for_md08)
        if authorized < 1:
            raise ExecutionSafetyError("MD08_SLICE_BUDGET_EXHAUSTED")
        now = self._now()
        return SliceBudget(
            max_windows=self._max_windows,
            spendable_slots=budget.spendable_for_md08,
            windows_authorized=authorized,
            wall_deadline=now + timedelta(seconds=self._slice_wall),
            transport_timeout_seconds=self._transport_timeout,
        )

    def advisory_preflight(
        self, credentials: KisCredentials,
    ) -> HttpPreflight:
        """Advisory only — concurrent MD05 may spend after this returns."""
        self._require_enabled()
        snap = self._shared.inspect_http_preflight(
            credentials, allow_new_token=self._allow_new_token,
        )
        if snap.advisory_only is not True:
            raise ExecutionSafetyError("MD08_EXEC_PREFLIGHT_CONTRACT")
        return snap

    @contextmanager
    def execution_lock(self) -> Iterator[None]:
        """Acquire MD06 collector lock; bind ownership to this thread."""
        self._require_enabled()
        if self._owner_thread_id is not None:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REENTRY_FORBIDDEN")
        with acquire_md06_collector_lock(
            self._md06_dir,
            timeout_seconds=self._lock_timeout,
            sleeper=self._sleeper,
            clock=self._mono,
        ):
            self._owner_thread_id = threading.get_ident()
            self._owner_token = (self._owner_token % 1_000_000) + 1
            self._windows_used = 0
            self._http_calls = 0
            self._slice_deadline = self._now() + timedelta(seconds=self._slice_wall)
            self._slice_mono_deadline = self._mono() + self._slice_wall
            try:
                yield
            finally:
                self._owner_thread_id = None
                self._slice_deadline = None
                self._slice_mono_deadline = None
                self._windows_used = 0
                self._http_calls = 0

    def start_or_resume_wait(self) -> JobRecord:
        self._require_enabled()
        self._require_owner()
        job = self._store.load_job()
        self._require_approval_match(job)
        if job.state == "PENDING":
            return self._store.start()
        if job.state == "PAUSED":
            return self._store.resume()
        if job.state == "RUNNING":
            raise ExecutionSafetyError("MD08_EXEC_DUPLICATE_RUN")
        raise ExecutionSafetyError("MD08_EXEC_TERMINAL_JOB")

    def resume_http_replay(self, key: str) -> JobRecord:
        self._require_enabled()
        self._require_owner()
        job = self._store.load_job()
        self._require_approval_match(job)
        if job.state != "PAUSED":
            raise ExecutionSafetyError("MD08_EXEC_INVALID_RESUME")
        return self._store.resume_http_window_replay(key)

    def recover_stale_running(self, key: str) -> JobRecord:
        self._require_enabled()
        self._require_owner()
        job = self._store.load_job()
        self._require_approval_match(job)
        if job.state != "RUNNING":
            raise ExecutionSafetyError("MD08_EXEC_INVALID_RECOVERY")
        return self._store.recover_interrupted_running(key, reason="MD08_CRASH_RECOVERY")

    def cancel(self, *, reason: str = "MD08_CANCELLED_BY_OWNER") -> JobRecord:
        self._require_enabled()
        self._require_owner()
        job = self._store.load_job()
        self._require_approval_match(job)
        return self._store.cancel(reason=reason)

    def pause_wait(self, *, reason: str) -> JobRecord:
        """Wait pause. Forbidden while any durable HTTP intent is active."""
        self._require_enabled()
        self._require_owner()
        if reason not in WAIT_PAUSE_REASONS:
            raise ExecutionSafetyError("MD08_EXEC_WAIT_REASON_INVALID")
        job = self._store.load_job()
        self._require_approval_match(job)
        state = self._store.load_state()
        for progress in state.instruments.values():
            if progress.http_intent_phase in ("INTENT_RECORDED", "REQUEST_ATTEMPTED"):
                raise ExecutionSafetyError("MD08_EXEC_WAIT_WHILE_HTTP_INTENT_FORBIDDEN")
        return self._store.pause(reason=reason)

    def _enforce_slice_budget(self) -> None:
        if self._slice_deadline is None or self._slice_mono_deadline is None:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REQUIRED")
        if self._now() > self._slice_deadline:
            raise ExecutionSafetyError("MD08_EXEC_SLICE_DEADLINE")
        if self._mono() > self._slice_mono_deadline:
            raise ExecutionSafetyError("MD08_EXEC_SLICE_DEADLINE")
        if self._windows_used >= self._max_windows:
            raise ExecutionSafetyError("MD08_SLICE_BUDGET_EXHAUSTED")

    def _charge_slice_attempt(self) -> None:
        """Deduct slice/window budget at real HTTP attempt start (not on success)."""
        self._enforce_slice_budget()
        self._windows_used += 1
        self._http_calls += 1
        if self._windows_used > self._max_windows:
            raise ExecutionSafetyError("MD08_SLICE_BUDGET_EXHAUSTED")

    def _live_gate_checks(
        self,
        snap: HttpCriticalSnapshot,
        *,
        schedule_provider: ScheduleProvider,
        bound: BoundDailyRequest,
        attempt_id: str,
        job_id: str,
        allow_existing_same_intent: bool,
    ) -> None:
        """Authoritative checks under KIS flock (progress flock already held)."""
        # Monotonic slice deadline must hold inside the critical gate too.
        if self._slice_mono_deadline is None or self._mono() > self._slice_mono_deadline:
            raise ExecutionSafetyError("MD08_EXEC_SLICE_DEADLINE")
        if self._slice_deadline is None or self._now() > self._slice_deadline:
            raise ExecutionSafetyError("MD08_EXEC_SLICE_DEADLINE")
        if not snap.quote_spacing_ok:
            raise ExecutionSafetyError("MD08_PREFLIGHT_SPACING")
        readiness = snap.token_readiness.code
        if readiness == TOKEN_ISSUE_GAP_ACTIVE:
            raise ExecutionSafetyError("MD08_TOKEN_NOT_READY_GAP")
        if readiness not in (TOKEN_USABLE, TOKEN_ISSUABLE):
            raise ExecutionSafetyError("MD08_PREFLIGHT_TOKEN")
        if readiness == TOKEN_ISSUABLE and not self._allow_new_token:
            raise ExecutionSafetyError("MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED")
        if snap.used_requests_24h >= MD08_SPEND_CAP:
            raise ExecutionSafetyError("MD08_USED_AT_OR_ABOVE_SPEND_CAP")
        kr, us = self._refresh_schedules(schedule_provider)
        gate = self.revalidate_dual_market(
            md06_kr=kr,
            md06_us=us,
            used_requests_24h=snap.used_requests_24h,
            token_usable_cached=readiness == TOKEN_USABLE,
            token_may_need_new_issue=snap.needs_token,
        )
        if not gate.allowed or gate.budget is None:
            raise ExecutionSafetyError(gate.reason_code or "MD08_BUDGET_RESERVATION_SHORTFALL")
        slots_needed = 2 if snap.phase == "BEFORE_TOKEN_POST" or snap.needs_token else 1
        if snap.phase == "BEFORE_QUOTE_GET":
            slots_needed = 1
        if snap.slots_remaining < slots_needed:
            raise ExecutionSafetyError("MD08_PREFLIGHT_CAP")
        if gate.budget.spendable_for_md08 < 1:
            raise ExecutionSafetyError("MD08_BUDGET_RESERVATION_SHORTFALL")
        # Approval / cancel / attempt under held progress lock.
        state = self._store.load_state()
        job = state.job
        self._require_approval_match(job)
        if job.job_id != job_id or job.state != "RUNNING":
            raise ExecutionSafetyError("MD08_EXEC_CANCELLED")
        progress = state.instruments[bound.key]
        if progress.state != "RUNNING":
            raise ExecutionSafetyError("MD08_EXEC_INSTRUMENT_NOT_RUNNING")
        if progress.current_attempt_id != attempt_id:
            raise ExecutionSafetyError("MD08_EXEC_ATTEMPT_IDENTITY_MISMATCH")
        window = self._store.current_window(bound.key)
        if window is None or window.start != bound.window.start or window.end != bound.window.end:
            raise ExecutionSafetyError("MD08_EXEC_WINDOW_MISMATCH")
        # Same call_quote token→quote may reuse the intent created for this attempt.
        # External re-entry is blocked at authorized_http_get entry when intent≠NONE.
        if progress.http_intent_phase == "NONE":
            self._store.record_http_intent(bound.key)
            progress = self._store.load_progress(bound.key)
        elif not allow_existing_same_intent:
            raise ExecutionSafetyError("MD08_EXEC_ACTIVE_INTENT_REQUIRES_RECOVERY")
        if progress.http_intent_phase not in ("INTENT_RECORDED", "REQUEST_ATTEMPTED"):
            raise ExecutionSafetyError("MD08_PROGRESS_HTTP_INTENT_REQUIRED")
        if progress.http_intent_attempt_id != attempt_id:
            raise ExecutionSafetyError("MD08_PROGRESS_HTTP_INTENT_MISMATCH")

    def _assert_transport_priority(self, provider: ScheduleProvider) -> None:
        """Last schedule-only gate after durable debit, before transport entry.

        Called on the existing lock owner thread under MD06 -> MD08 -> KIS.
        Never reacquire those locks or refund a conservatively recorded debit.
        The bound ops provider checks linked backup facts in the same read.
        """
        self._require_owner()
        kr, us = self._refresh_schedules(provider)
        for sched in (kr, us):
            if sched.schedule_clarity != "KNOWN":
                raise ExecutionSafetyError("MD08_MD06_SCHEDULE_UNCLEAR")
            if sched.in_collection_window:
                raise ExecutionSafetyError("MD08_MD06_WINDOW_OPEN")
            if sched.timer_active or sched.collector_lock_held:
                raise ExecutionSafetyError("MD08_C5C_MD06_PRIORITY_BLOCKED")
        now = self._now()
        pressure = self._next_md06_pressure_at(kr, us)
        if pressure is not None and (pressure - now).total_seconds() < MD06_HEADROOM_SECONDS:
            raise ExecutionSafetyError("MD08_MD06_HEADROOM_INSUFFICIENT")
        if self._slice_deadline is None or now >= self._slice_deadline:
            raise ExecutionSafetyError("MD08_EXEC_SLICE_DEADLINE")
        if self._slice_mono_deadline is None or self._mono() >= self._slice_mono_deadline:
            raise ExecutionSafetyError("MD08_EXEC_SLICE_DEADLINE")

    def authorized_http_get(
        self,
        *,
        key: str,
        credentials: KisCredentials,
        transport: Transport,
        exchange_mic: str,
        schedule_provider: ScheduleProvider,
        live_enabled: bool = False,
    ) -> Mapping[str, object]:
        """One bounded RAW daily GET under md06→md08→kis lock order.

        Caller must not pass free path/TR/params — bound from approval identity
        + current window. Default live_enabled=False ⇒ zero outbound calls.

        Active durable HTTP intent at entry is rejected — external re-call must
        recover/replay to mint a new attempt id. Within one ``call_quote``,
        token POST → quote GET may reuse the same invocation intent.
        """
        self._require_enabled()
        self._require_owner()
        if not live_enabled:
            raise ExecutionSafetyError("MD08_EXEC_LIVE_DISABLED")
        # Synthetic/controller live_enabled still does not satisfy C2/C3 hard
        # timeout gates required before real MiniPC activation.
        if not (
            C2_FINITE_TRANSPORT_TIMEOUT_REQUIRED
            and C3_PROCESS_HARD_TIMEOUT_REQUIRED
            and LIVE_ACTIVATION_REQUIRES_C2_C3_TIMEOUTS
        ):
            raise ExecutionSafetyError("MD08_EXEC_LIVE_TIMEOUT_GATES_INCOMPLETE")
        self._enforce_slice_budget()

        job = self._store.load_job()
        self._require_approval_match(job)
        if job.state != "RUNNING":
            raise ExecutionSafetyError("MD08_EXEC_JOB_NOT_RUNNING")
        if (key.split(":")[0], key.split(":")[1]) not in {
            (m, s) for m, s in self._approval.approved_instruments  # type: ignore[union-attr]
        }:
            raise ExecutionSafetyError("MD08_EXEC_INSTRUMENT_OUTSIDE_APPROVAL")

        # Advisory snapshot only (document concurrency with MD05).
        advisory = self.advisory_preflight(credentials)
        assert advisory.advisory_only is True

        kr, us = self._refresh_schedules(schedule_provider)
        gate = self.revalidate_dual_market(
            md06_kr=kr,
            md06_us=us,
            used_requests_24h=advisory.used_requests_24h,
            token_usable_cached=advisory.token_readiness.code == TOKEN_USABLE,
            token_may_need_new_issue=advisory.needs_token,
        )
        if not gate.allowed or gate.budget is None:
            self._store.pause(reason=gate.reason_code or "MD08_BUDGET_RESERVATION_SHORTFALL")
            raise ExecutionSafetyError(gate.reason_code or "MD08_BUDGET_RESERVATION_SHORTFALL")
        slice_budget = self.bound_slice(gate.budget)
        if self._windows_used >= slice_budget.windows_authorized:
            raise ExecutionSafetyError("MD08_SLICE_BUDGET_EXHAUSTED")

        window = self._store.current_window(key)
        if window is None:
            raise ExecutionSafetyError("MD08_PROGRESS_NO_CURRENT_WINDOW")
        bound = bind_raw_daily_request(key=key, exchange_mic=exchange_mic, window=window)
        attempt_id = self._store.current_attempt_id(key)
        job_id = job.job_id

        class _Gate:
            def __init__(gate_self, controller: Md08ExecutionSafetyController):
                gate_self._c = controller
                gate_self.http_started = False
                gate_self.intent_owned = False

            def _abort_if_pre_debit(gate_self) -> None:
                if gate_self.http_started:
                    return
                try:
                    gate_self._c._store.abort_intent_before_http(
                        key, attempt_id=attempt_id,
                    )
                except ProgressStoreError:
                    pass

            def before_token_http(gate_self, snap: HttpCriticalSnapshot) -> None:
                try:
                    gate_self._c._live_gate_checks(
                        snap, schedule_provider=schedule_provider, bound=bound,
                        attempt_id=attempt_id, job_id=job_id,
                        allow_existing_same_intent=False,
                    )
                    gate_self.intent_owned = True
                    # Charge slice at first real HTTP attempt start (token POST).
                    gate_self._c._charge_slice_attempt()
                except ExecutionSafetyError:
                    gate_self._abort_if_pre_debit()
                    raise
                gate_self.http_started = True

            def before_quote_http(gate_self, snap: HttpCriticalSnapshot) -> None:
                try:
                    gate_self._c._live_gate_checks(
                        snap, schedule_provider=schedule_provider, bound=bound,
                        attempt_id=attempt_id, job_id=job_id,
                        # Same call_quote: token already created intent for this attempt.
                        allow_existing_same_intent=gate_self.intent_owned
                        or gate_self.http_started,
                    )
                    gate_self.intent_owned = True
                    if not gate_self.http_started:
                        # Cached-token path: first HTTP is the quote GET.
                        gate_self._c._charge_slice_attempt()
                except ExecutionSafetyError:
                    gate_self._abort_if_pre_debit()
                    raise
                gate_self.http_started = True

        critical = _Gate(self)
        if self._slice_mono_deadline is None:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REQUIRED")
        remaining = max(self._slice_mono_deadline - self._mono(), 0.0)
        if remaining <= 0:
            raise ExecutionSafetyError("MD08_EXEC_SLICE_DEADLINE")
        timeout = min(self._transport_timeout, remaining)
        if type(timeout) not in (int, float) or timeout <= 0 or timeout != timeout:
            raise ExecutionSafetyError("MD08_EXEC_TRANSPORT_TIMEOUT_INVALID")
        if timeout == float("inf"):
            raise ExecutionSafetyError("MD08_EXEC_TRANSPORT_TIMEOUT_INVALID")
        deadline = self._mono() + float(timeout)
        wrapped = _TimeoutTransport(
            transport, deadline=deadline, clock=self._mono,
            before_transport=lambda: self._assert_transport_priority(schedule_provider),
        )

        # Hold progress flock across call_quote so gate can mutate intent
        # without taking md08 lock under KIS flock (deadlock-safe).
        with self._store.hold_lock():
            # Block external re-entry while durable intent is still active.
            entry = self._store.load_progress(key)
            if entry.http_intent_phase in ("INTENT_RECORDED", "REQUEST_ATTEMPTED"):
                raise ExecutionSafetyError("MD08_EXEC_ACTIVE_INTENT_REQUIRES_RECOVERY")
            try:
                result = self._shared.call_quote(
                    credentials,
                    wrapped,
                    path=bound.path,
                    tr_id=bound.tr_id,
                    params=dict(bound.params),
                    live_enabled=True,
                    allow_new_token=self._allow_new_token,
                    critical_gate=critical,
                )
            except ExecutionSafetyError as exc:
                reason = str(exc)
                if reason in WAIT_PAUSE_REASONS:
                    # Only pause as wait if intent was aborted (no HTTP).
                    progress = self._store.load_progress(key)
                    if progress.http_intent_phase == "NONE":
                        self._store.pause(reason=reason)
                elif critical.http_started:
                    try:
                        self._store.mark_http_request_attempted(key)
                    except ProgressStoreError:
                        pass
                raise
            except KisSharedStateError as exc:
                if critical.http_started:
                    try:
                        self._store.mark_http_request_attempted(key)
                    except ProgressStoreError:
                        pass
                raise ExecutionSafetyError(str(exc)) from exc
            except Exception as exc:
                if critical.http_started:
                    try:
                        self._store.mark_http_request_attempted(key)
                    except ProgressStoreError:
                        pass
                raise ExecutionSafetyError("MD08_EXEC_TRANSPORT_FAILED") from exc

            self._store.mark_http_request_attempted(key)
            after = self._store.load_progress(key)
            if after.current_attempt_id != attempt_id:
                raise ExecutionSafetyError("MD08_EXEC_ATTEMPT_IDENTITY_MISMATCH")
            if after.http_intent_phase != "REQUEST_ATTEMPTED":
                raise ExecutionSafetyError("MD08_EXEC_HTTP_PHASE_CORRUPT")

        return result


def is_md08_execution_enabled() -> bool:
    return _env_flag(ENV_ENABLED)


__all__ = (
    "C1_PRECALL_TIMEOUT_IS_NOT_IN_FLIGHT_PASS",
    "C2_FINITE_TRANSPORT_TIMEOUT_REQUIRED",
    "C3_PROCESS_HARD_TIMEOUT_REQUIRED",
    "DEFAULT_LOCK_TIMEOUT_SECONDS",
    "DEFAULT_MAX_WINDOWS_PER_SLICE",
    "DEFAULT_SLICE_WALL_SECONDS",
    "DEFAULT_TRANSPORT_TIMEOUT_SECONDS",
    "ENV_ALLOW_NEW_TOKEN",
    "ENV_ENABLED",
    "BoundDailyRequest",
    "ExecutionGateDecision",
    "ExecutionSafetyError",
    "LIVE_ACTIVATION_REQUIRES_C2_C3_TIMEOUTS",
    "MD06_COLLECTOR_LOCK",
    "MD06_HEADROOM_SECONDS",
    "Md08ExecutionSafetyController",
    "POLICY_VERSION",
    "SliceBudget",
    "acquire_md06_collector_lock",
    "bind_raw_daily_request",
    "is_md08_execution_enabled",
    "observe_md06_schedule",
)
