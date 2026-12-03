"""MD08C1: long-history execution safety controller (default OFF).

Real mutual exclusion with MD06 collector lock + KisSharedState pre-HTTP
gates. No collector CLI/API wiring (MD08C2/C3). No live KIS by default.
Synthetic clock/ledger/schedule/transport only in tests.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import stat
import time
from typing import Callable, Iterator, Literal, Mapping

from app.kis_readonly import KisCredentials, Transport
from app.kis_shared_state import (
    HttpPreflight,
    KisSharedState,
    KisSharedStateError,
    MIN_QUOTE_GAP,
    MIN_TOKEN_ISSUE_GAP,
    TOKEN_ISSUE_GAP_ACTIVE,
    TOKEN_ISSUABLE,
    TOKEN_USABLE,
)
from app.md08_long_history_planner import (
    AUTO_REQUEST_CAP,
    MANUAL_REQUEST_CAP,
    MD08_SPEND_CAP,
    MD08C_CONTRACT,
    BudgetLedgerInput,
    BudgetReservation,
    Md06ScheduleInput,
    PilotApproval,
    allow_md08_for_market,
    md06_collection_window_open,
    reserve_md08_budget,
    validate_pilot_approval,
)
from app.md08_progress_store import (
    MAX_HTTP_WINDOW_REPLAYS,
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

# Re-export contract flags for docs/tests.
assert MD08C_CONTRACT.real_md06_mutual_exclusion_required is True
assert AUTO_REQUEST_CAP == MD08_SPEND_CAP == 40
assert MANUAL_REQUEST_CAP == 60
assert MIN_QUOTE_GAP == 1.25
assert MIN_TOKEN_ISSUE_GAP == 24 * 3600
assert MAX_HTTP_WINDOW_REPLAYS == 3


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


@dataclass(frozen=True, slots=True)
class SliceBudget:
    """Bounded slice under MD08 spend cap ≤40 after MD06 reservation."""

    max_windows: int
    spendable_slots: int
    windows_authorized: int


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


@contextmanager
def acquire_md06_collector_lock(
    directory: Path,
    *,
    timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    poll_seconds: float = DEFAULT_LOCK_POLL_SECONDS,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[None]:
    """Exclusive flock on md06-collector.lock. Never creates MD06 markers.

    Bounded wait then fail closed. Safe release in finally.
    """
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
    """Default-OFF execution safety. No CLI/collector wiring.

    Lock order (MD08A):
    1. Schedule revalidation (read-only)
    2. md06-collector.lock (shared with MD06; no markers)
    3. MD08 progress flock (via store)
    4. KisSharedState flock for pre-HTTP + call_quote
    """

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
        request_cap: int = AUTO_REQUEST_CAP,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        self._md06_dir = Path(md06_state_dir)
        self._store = progress_store
        self._shared = shared_state
        self._enabled = _env_flag(ENV_ENABLED) if enabled is None else bool(enabled)
        self._allow_new_token = (
            _env_flag(ENV_ALLOW_NEW_TOKEN) if allow_new_token is None else bool(allow_new_token)
        )
        self._approval = approval
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock_timeout = lock_timeout_seconds
        self._sleeper = sleeper
        if type(max_windows_per_slice) is not int or max_windows_per_slice < 1:
            raise ExecutionSafetyError("MD08_EXEC_SLICE_INVALID")
        self._max_windows = max_windows_per_slice
        if request_cap not in (AUTO_REQUEST_CAP, MANUAL_REQUEST_CAP):
            raise ExecutionSafetyError("MD08_EXEC_REQUEST_CAP_INVALID")
        self._request_cap = request_cap
        self._holding_exec_lock = False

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

    def revalidate_dual_market(
        self,
        *,
        md06_kr: Md06ScheduleInput,
        md06_us: Md06ScheduleInput,
        used_requests_24h: int,
        token_usable_cached: bool,
        token_may_need_new_issue: bool,
    ) -> ExecutionGateDecision:
        """Recompute KR/US window/TZ and budget; fail closed on unclear."""
        self._require_enabled()
        now = self._now()
        # Re-observe windows from clock so stale caller flags cannot bypass TZ/DST.
        kr = observe_md06_schedule(
            "KR",
            now,
            timer_active=md06_kr.timer_active,
            collector_lock_held=md06_kr.collector_lock_held,
            active_target_count=md06_kr.active_target_count,
            schedule_clarity=md06_kr.schedule_clarity,
            next_timer_fire_at=md06_kr.next_timer_fire_at,
        )
        us = observe_md06_schedule(
            "US",
            now,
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
        # Either market busy/unclear ⇒ deny (planner allow still ≠ execution).
        for market, sched in (("KR", kr), ("US", us)):
            decision = allow_md08_for_market(
                market, now, schedule=sched, md06_kr=kr, md06_us=us, budget=budget,
            )
            if not decision.allowed:
                return ExecutionGateDecision(
                    allowed=False,
                    reason_code=decision.reason_code,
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
        return SliceBudget(
            max_windows=self._max_windows,
            spendable_slots=budget.spendable_for_md08,
            windows_authorized=authorized,
        )

    @contextmanager
    def execution_lock(self) -> Iterator[None]:
        """Acquire real MD06 collector lock (no markers). Nested forbid."""
        self._require_enabled()
        if self._holding_exec_lock:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REENTRY_FORBIDDEN")
        with acquire_md06_collector_lock(
            self._md06_dir,
            timeout_seconds=self._lock_timeout,
            sleeper=self._sleeper,
        ):
            self._holding_exec_lock = True
            try:
                yield
            finally:
                self._holding_exec_lock = False

    def start_or_resume_wait(self) -> JobRecord:
        """Start PENDING or wait-resume PAUSED. Blocks if HTTP intent active."""
        self._require_enabled()
        if not self._holding_exec_lock:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REQUIRED")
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
        """HTTP replay resume; burns only the named instrument."""
        self._require_enabled()
        if not self._holding_exec_lock:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REQUIRED")
        job = self._store.load_job()
        self._require_approval_match(job)
        if job.state != "PAUSED":
            raise ExecutionSafetyError("MD08_EXEC_INVALID_RESUME")
        return self._store.resume_http_window_replay(key)

    def recover_stale_running(self, key: str) -> JobRecord:
        """Stale RUNNING recovery only under real execution lock."""
        self._require_enabled()
        if not self._holding_exec_lock:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REQUIRED")
        job = self._store.load_job()
        self._require_approval_match(job)
        if job.state != "RUNNING":
            raise ExecutionSafetyError("MD08_EXEC_INVALID_RECOVERY")
        return self._store.recover_interrupted_running(key, reason="MD08_CRASH_RECOVERY")

    def cancel(self, *, reason: str = "MD08_CANCELLED_BY_OWNER") -> JobRecord:
        self._require_enabled()
        if not self._holding_exec_lock:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REQUIRED")
        job = self._store.load_job()
        self._require_approval_match(job)
        return self._store.cancel(reason=reason)

    def _preflight_under_shared_flock(
        self,
        credentials: KisCredentials,
        *,
        md06_kr: Md06ScheduleInput,
        md06_us: Md06ScheduleInput,
    ) -> tuple[HttpPreflight, BudgetReservation]:
        """Immediate pre-HTTP revalidation under KisSharedState flock."""
        preflight = self._shared.inspect_http_preflight(
            credentials, allow_new_token=self._allow_new_token,
        )
        gate = self.revalidate_dual_market(
            md06_kr=md06_kr,
            md06_us=md06_us,
            used_requests_24h=preflight.used_requests_24h,
            token_usable_cached=preflight.token_readiness.code == TOKEN_USABLE,
            token_may_need_new_issue=preflight.needs_token,
        )
        if not gate.allowed or gate.budget is None:
            raise ExecutionSafetyError(gate.reason_code or "MD08_BUDGET_RESERVATION_SHORTFALL")
        if not preflight.quote_spacing_ok:
            raise ExecutionSafetyError("MD08_PREFLIGHT_SPACING")
        readiness = preflight.token_readiness.code
        if readiness == TOKEN_ISSUE_GAP_ACTIVE:
            raise ExecutionSafetyError("MD08_TOKEN_NOT_READY_GAP")
        if readiness not in (TOKEN_USABLE, TOKEN_ISSUABLE):
            raise ExecutionSafetyError("MD08_PREFLIGHT_TOKEN")
        if readiness == TOKEN_ISSUABLE and not self._allow_new_token:
            raise ExecutionSafetyError("MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED")
        slots_needed = 2 if preflight.needs_token else 1
        # Effective MD08 spend never exceeds 40 even when shared cap is 60.
        effective_used = preflight.used_requests_24h
        if effective_used >= MD08_SPEND_CAP:
            raise ExecutionSafetyError("MD08_USED_AT_OR_ABOVE_SPEND_CAP")
        if gate.budget.spendable_for_md08 < 1:
            raise ExecutionSafetyError("MD08_BUDGET_RESERVATION_SHORTFALL")
        if preflight.slots_remaining < slots_needed:
            raise ExecutionSafetyError("MD08_PREFLIGHT_CAP")
        # Manual shared 60 must not authorize MD08 rolling >40.
        if self._request_cap == MANUAL_REQUEST_CAP:
            if min(self._request_cap, MD08_SPEND_CAP) - effective_used - gate.budget.reserved_total < 1:
                raise ExecutionSafetyError("MD08_BUDGET_RESERVATION_SHORTFALL")
        return preflight, gate.budget

    def authorized_http_get(
        self,
        *,
        key: str,
        credentials: KisCredentials,
        transport: Transport,
        path: str,
        tr_id: str,
        params: Mapping[str, str],
        md06_kr: Md06ScheduleInput,
        md06_us: Md06ScheduleInput,
        live_enabled: bool = False,
    ) -> Mapping[str, object]:
        """Record durable intent, revalidate under flock, then call_quote once.

        Default live_enabled=False ⇒ zero outbound calls. Never creates MD06
        markers. After a real attempt, normal resume() is forbidden.
        """
        self._require_enabled()
        if not self._holding_exec_lock:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REQUIRED")
        if not live_enabled:
            raise ExecutionSafetyError("MD08_EXEC_LIVE_DISABLED")

        job = self._store.load_job()
        self._require_approval_match(job)
        if job.state != "RUNNING":
            raise ExecutionSafetyError("MD08_EXEC_JOB_NOT_RUNNING")
        progress = self._store.load_progress(key)
        if progress.state != "RUNNING":
            raise ExecutionSafetyError("MD08_EXEC_INSTRUMENT_NOT_RUNNING")
        market, symbol = key.split(":", 1)
        if instrument_key(market, symbol) != key:
            raise ExecutionSafetyError("MD08_EXEC_INSTRUMENT_IDENTITY_INVALID")
        if (market, symbol) not in {
            (m, s) for m, s in self._approval.approved_instruments  # type: ignore[union-attr]
        }:
            raise ExecutionSafetyError("MD08_EXEC_INSTRUMENT_OUTSIDE_APPROVAL")

        # Pre-intent schedule/budget gate (wait without burning replay).
        # Ledger used count comes from a flock preflight snapshot.
        try:
            snap = self._shared.inspect_http_preflight(
                credentials, allow_new_token=self._allow_new_token,
            )
        except KisSharedStateError as exc:
            raise ExecutionSafetyError(str(exc)) from exc
        gate = self.revalidate_dual_market(
            md06_kr=md06_kr,
            md06_us=md06_us,
            used_requests_24h=snap.used_requests_24h,
            token_usable_cached=snap.token_readiness.code == TOKEN_USABLE,
            token_may_need_new_issue=snap.needs_token,
        )
        if not gate.allowed or gate.budget is None:
            self._store.pause(reason=gate.reason_code or "MD08_BUDGET_RESERVATION_SHORTFALL")
            raise ExecutionSafetyError(gate.reason_code or "MD08_BUDGET_RESERVATION_SHORTFALL")
        self.bound_slice(gate.budget)

        # Durable intent BEFORE request. Crash here ⇒ still replay-eligible.
        self._store.record_http_intent(key)

        # Immediate under-flock revalidation (TOCTOU). Known no-HTTP failure
        # clears intent so wait resume does not burn replay.
        try:
            self._preflight_under_shared_flock(
                credentials, md06_kr=md06_kr, md06_us=md06_us,
            )
        except ExecutionSafetyError as exc:
            reason = str(exc)
            if reason in WAIT_PAUSE_REASONS or reason.startswith("MD08_"):
                self._store.clear_http_intent(key)
                pause_reason = reason if reason in WAIT_PAUSE_REASONS else "MD08_PAUSED"
                if reason in WAIT_PAUSE_REASONS:
                    pause_reason = reason
                self._store.pause(reason=pause_reason)
            raise

        # Re-check cancel/approval after intent (fail closed).
        job = self._store.load_job()
        if job.state != "RUNNING":
            raise ExecutionSafetyError("MD08_EXEC_CANCELLED")
        self._require_approval_match(job)
        attempt_before = self._store.current_attempt_id(key)

        try:
            result = self._shared.call_quote(
                credentials,
                transport,
                path=path,
                tr_id=tr_id,
                params=params,
                live_enabled=True,
                allow_new_token=self._allow_new_token,
            )
        except KisSharedStateError as exc:
            # Quota may already be debited — mark attempted so resume bypass is forbidden.
            try:
                self._store.mark_http_request_attempted(key)
            except ProgressStoreError:
                pass
            raise ExecutionSafetyError(str(exc)) from exc
        except Exception as exc:
            try:
                self._store.mark_http_request_attempted(key)
            except ProgressStoreError:
                pass
            raise ExecutionSafetyError("MD08_EXEC_TRANSPORT_FAILED") from exc

        self._store.mark_http_request_attempted(key)
        after = self._store.load_progress(key)
        if after.current_attempt_id != attempt_before:
            raise ExecutionSafetyError("MD08_EXEC_ATTEMPT_IDENTITY_MISMATCH")
        if after.http_intent_phase != "REQUEST_ATTEMPTED":
            raise ExecutionSafetyError("MD08_EXEC_HTTP_PHASE_CORRUPT")
        return result

    def pause_wait(self, *, reason: str) -> JobRecord:
        """Wait/budget/token/MD06 pause; forbids burning HTTP replay."""
        self._require_enabled()
        if not self._holding_exec_lock:
            raise ExecutionSafetyError("MD08_EXEC_LOCK_REQUIRED")
        if reason not in WAIT_PAUSE_REASONS:
            raise ExecutionSafetyError("MD08_EXEC_WAIT_REASON_INVALID")
        job = self._store.load_job()
        self._require_approval_match(job)
        # Ensure no REQUEST_ATTEMPTED slips through as a wait pause.
        state = self._store.load_state()
        for progress in state.instruments.values():
            if progress.http_intent_phase == "REQUEST_ATTEMPTED":
                raise ExecutionSafetyError("MD08_EXEC_WAIT_AFTER_HTTP_FORBIDDEN")
            if progress.http_intent_phase == "INTENT_RECORDED":
                self._store.clear_http_intent(progress.instrument_key)
        return self._store.pause(reason=reason)


def is_md08_execution_enabled() -> bool:
    return _env_flag(ENV_ENABLED)


__all__ = (
    "DEFAULT_LOCK_TIMEOUT_SECONDS",
    "DEFAULT_MAX_WINDOWS_PER_SLICE",
    "ENV_ALLOW_NEW_TOKEN",
    "ENV_ENABLED",
    "ExecutionGateDecision",
    "ExecutionSafetyError",
    "MD06_COLLECTOR_LOCK",
    "Md08ExecutionSafetyController",
    "POLICY_VERSION",
    "SliceBudget",
    "acquire_md06_collector_lock",
    "is_md08_execution_enabled",
    "observe_md06_schedule",
)
