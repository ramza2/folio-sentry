"""MD08B1: pure offline long-history window / budget / allow-to-run planner.

No HTTP, DB, KIS credentials, Docker, or host schedule side effects.
MD08C must still implement real mutual exclusion and pre-HTTP revalidation;
planner outputs alone are not a live-safety proof.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal, Sequence
from zoneinfo import ZoneInfo

POLICY_VERSION = "MD08B1_PLANNER_V1"

# App fetch_daily gate: (end - start).days <= 99 → inclusive span ≤100 calendar days.
MAX_INCLUSIVE_CALENDAR_DAYS = 100
MAX_SPAN_DELTA_DAYS = MAX_INCLUSIVE_CALENDAR_DAYS - 1  # 99

AUTO_REQUEST_CAP = 40
MANUAL_REQUEST_CAP = 60
# MD08 itself never spends above the auto cap, even when the shared ledger
# is observed under the manual 60 ceiling.
MD08_SPEND_CAP = AUTO_REQUEST_CAP
MD06_MAX_TARGETS = 15
MIN_TOKEN_ISSUE_GAP_SECONDS = 24 * 3600

# Planning estimates only (1 GET / window). Not measured live volume.
DEPTH_CALENDAR_DAYS: dict[str, int] = {"1Y": 365, "3Y": 1095, "5Y": 1825}
PLANNING_WINDOWS_ESTIMATE: dict[str, int] = {"1Y": 4, "3Y": 11, "5Y": 19}

PILOT_DEPTH: Literal["1Y"] = "1Y"
PILOT_INSTRUMENTS: frozenset[tuple[str, str]] = frozenset({
    ("KR", "005930"),
    ("US", "AAPL"),
})

ZONES = {"KR": "Asia/Seoul", "US": "America/New_York"}
# Host timers fire market-local 07:00; MiniPC wall clock is typically KST.
MD06_TIMER_LOCAL_HOUR = 7
MD06_WINDOW_WEEKDAYS = frozenset({1, 2, 3, 4, 5})  # Tue-Sat
MD06_WINDOW_START_HOUR = 6
MD06_WINDOW_END_HOUR = 12

Market = Literal["KR", "US"]
TargetDepth = Literal["1Y", "3Y", "5Y"]
JobApprovalScope = Literal["PILOT_1Y_005930_AAPL"]


class PlannerError(ValueError):
    """Fixed error code only; never prices, secrets, or upstream bodies."""


@dataclass(frozen=True, slots=True)
class CalendarWindow:
    """Inclusive market-local calendar window for one planned fetch_daily."""

    start: date
    end: date

    @property
    def inclusive_days(self) -> int:
        return (self.end - self.start).days + 1


@dataclass(frozen=True, slots=True)
class InstrumentPlan:
    """Fixed-span plan for one approved instrument. Coverage remains unverified."""

    market: Market
    symbol: str
    target_depth: TargetDepth
    target_start: date
    target_end: date
    windows: tuple[CalendarWindow, ...]
    planning_window_estimate: int
    kr_calendar_days_are_not_trading_bar_counts: Literal[True] = True
    kr_official_max_rows_per_call: int | None = None  # 100 for KR; US UNCONFIRMED
    us_max_rows_per_call: None = None  # UNCONFIRMED
    coverage_verified: Literal[False] = False
    history_end_proven: Literal[False] = False


@dataclass(frozen=True, slots=True)
class PilotApproval:
    """Explicit owner approval contract. Merge/enablement is not approval."""

    scope: JobApprovalScope
    approval_id: str
    approved_depth: Literal["1Y"]
    approved_instruments: tuple[tuple[Market, str], ...]
    allow_auto_depth_expansion: Literal[False] = False
    allow_additional_instruments: Literal[False] = False


ScheduleClarity = Literal["KNOWN", "UNCLEAR"]


@dataclass(frozen=True, slots=True)
class Md06ScheduleInput:
    """Caller-supplied schedule facts. Planner never reads systemd itself.

    Both markets must be KNOWN before MD08 may reserve/spend. Active
    collection window, collector lock, or collect service/timer always beat
    MD08. Planner allow-to-run is not execution approval for MD08C.
    """

    market: Market
    in_collection_window: bool
    timer_active: bool
    collector_lock_held: bool
    active_target_count: int
    schedule_clarity: ScheduleClarity = "KNOWN"
    next_timer_fire_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BudgetLedgerInput:
    """Rolling 24h ledger + dynamic MD06/token reservation inputs."""

    used_requests_24h: int
    request_cap: int  # AUTO 40 or MANUAL 60 (shared ledger)
    md06_kr: Md06ScheduleInput
    md06_us: Md06ScheduleInput
    token_may_need_new_issue: bool
    token_usable_cached: bool
    token_new_issue_approved: bool = False  # default deny for MD08


@dataclass(frozen=True, slots=True)
class BudgetReservation:
    """Spendable MD08 slots after MD06 + token headroom.

    Shared ledger may report cap 40 or 60, but MD08 effective_cap is always
    min(shared_cap, 40). Rolling MD08 spend never exceeds 40.
    """

    request_cap: int
    effective_cap: int
    used_requests_24h: int
    reserved_md06_slots: int
    reserved_token_slots: int
    reserved_total: int
    spendable_for_md08: int
    pause_reason: str | None
    auto_cap: Literal[40] = AUTO_REQUEST_CAP
    manual_cap: Literal[60] = MANUAL_REQUEST_CAP
    md08_spend_cap: Literal[40] = MD08_SPEND_CAP
    min_token_issue_gap_seconds: Literal[86400] = MIN_TOKEN_ISSUE_GAP_SECONDS


@dataclass(frozen=True, slots=True)
class AllowToRunDecision:
    """Whether MD08 may *plan* to start/continue for one market right now.

    allowed=True is planner gating only — not MD08C execution approval.
    """

    market: Market
    allowed: bool
    reason_code: str | None
    md06_priority: Literal[True] = True
    both_markets_md06_reserved_first: Literal[True] = True
    planner_allow_is_not_execution_approval: Literal[True] = True
    bounded_slice_required: Literal[True] = True


@dataclass(frozen=True, slots=True)
class Md08cCollectorContract:
    """Explicit contracts MD08C must satisfy. Lock-check alone ≠ safety."""

    real_md06_mutual_exclusion_required: Literal[True] = True
    both_markets_md06_active_window_lock_service_priority: Literal[True] = True
    bounded_slice_required: Literal[True] = True
    pre_http_revalidation_required: Literal[True] = True
    lock_check_alone_insufficient: Literal[True] = True
    planner_output_is_not_live_safety_proof: Literal[True] = True
    planner_allow_is_not_execution_approval: Literal[True] = True
    progress_advance_only_after_db_commit: Literal[True] = True
    empty_short_never_proves_coverage_or_history_end: Literal[True] = True
    keep_auto_cap_40_manual_cap_60: Literal[True] = True
    md08_spend_cap_le_40: Literal[True] = True
    keep_24h_token_issue_gap: Literal[True] = True
    default_deny_new_token_for_md08: Literal[True] = True
    no_trade_signals_or_alerts: Literal[True] = True
    # MD08C1 execution-safety controller (default OFF; no CLI/ops wiring).
    execution_safety_controller_default_off: Literal[True] = True
    share_md06_collector_lock_without_markers: Literal[True] = True
    durable_http_intent_before_request: Literal[True] = True
    max_http_window_replays_3: Literal[True] = True
    wait_resume_must_not_burn_http_replay: Literal[True] = True
    peer_instrument_replay_isolation: Literal[True] = True
    stale_running_recovery_requires_execution_lock: Literal[True] = True
    collector_cli_wiring_deferred_to_c2_c3: Literal[True] = True
    c2_finite_transport_timeout_required_before_live: Literal[True] = True
    c3_process_hard_timeout_required_before_live: Literal[True] = True
    # MD08C2 collector adapter (default OFF; CLI/ops still C3).
    c2_collector_adapter_default_off: Literal[True] = True
    c2_in_flight_transport_timeout_implemented: Literal[True] = True
    c2_alone_does_not_authorize_live: Literal[True] = True
    # MD08C3: process hard timeout + CLI implemented; ops live still separate.
    c3_process_hard_timeout_still_required: Literal[False] = False
    c3_process_hard_timeout_implemented: Literal[True] = True
    c3_collector_cli_default_off: Literal[True] = True
    c3_ops_live_requires_separate_owner_approval: Literal[True] = True
    c3_alone_constants_do_not_authorize_live: Literal[True] = True
    # MD08C3 offline runtime: real MD08 HTTPS blocked until separate activation PR.
    c3_live_https_runtime_activated: Literal[False] = False
    pilot_db_identity_fixed_365d_only: Literal[True] = True
    progress_advance_only_after_db_commit_proof: Literal[True] = True
    conflict_uses_conflict_failure_ref_after_rollback: Literal[True] = True


MD08C_CONTRACT = Md08cCollectorContract()


def _require_market(market: str) -> Market:
    if market not in ZONES:
        raise PlannerError("MD08_INVALID_MARKET")
    return market  # type: ignore[return-value]


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise PlannerError("MD08_INVALID_CLOCK")
    return now


def inclusive_calendar_days(start: date, end: date) -> int:
    if not isinstance(start, date) or not isinstance(end, date):
        raise PlannerError("MD08_INVALID_DATE")
    if isinstance(start, datetime) or isinstance(end, datetime):
        raise PlannerError("MD08_INVALID_DATE")
    if start > end:
        raise PlannerError("MD08_INVALID_DATE_ORDER")
    return (end - start).days + 1


def assert_fetch_daily_window(start: date, end: date) -> CalendarWindow:
    """Mirror kis_readonly.fetch_daily inclusive ≤100 calendar-day gate."""
    days = inclusive_calendar_days(start, end)
    if days > MAX_INCLUSIVE_CALENDAR_DAYS or (end - start).days > MAX_SPAN_DELTA_DAYS:
        raise PlannerError("MD08_WINDOW_EXCEEDS_APP_CALENDAR_LIMIT")
    return CalendarWindow(start=start, end=end)


def kr_window_semantics_notes() -> tuple[str, ...]:
    """Correct KR wording: calendar-day limit ≠ trading-bar count claim."""
    return (
        "APP_LIMIT_LE_100_CALENDAR_DAYS",
        "KR_OFFICIAL_EXAMPLE_LE_100_ROWS_PER_CALL",
        "LE_100_CALENDAR_DAYS_DOES_NOT_MEAN_GT_100_VALID_TRADING_BARS",
        "EXACTLY_100_KR_ROWS_DOES_NOT_PROVE_FULL_WINDOW_COVERAGE",
        "US_MAX_ROWS_DEPTH_CONTINUATION_UNCONFIRMED",
    )


def validate_pilot_approval(approval: PilotApproval) -> None:
    if not isinstance(approval, PilotApproval):
        raise PlannerError("MD08_APPROVAL_INVALID")
    if approval.scope != "PILOT_1Y_005930_AAPL":
        raise PlannerError("MD08_APPROVAL_SCOPE_UNSUPPORTED")
    if approval.approved_depth != "1Y" or approval.allow_auto_depth_expansion is not False:
        raise PlannerError("MD08_AUTO_DEPTH_EXPANSION_FORBIDDEN")
    if approval.allow_additional_instruments is not False:
        raise PlannerError("MD08_ADDITIONAL_INSTRUMENTS_FORBIDDEN")
    if not isinstance(approval.approval_id, str) or not (8 <= len(approval.approval_id) <= 128):
        raise PlannerError("MD08_APPROVAL_ID_INVALID")
    expected = tuple(sorted(PILOT_INSTRUMENTS))
    got = tuple(sorted((m, s) for m, s in approval.approved_instruments))
    if got != expected or len(approval.approved_instruments) != 2:
        raise PlannerError("MD08_APPROVAL_INSTRUMENTS_MISMATCH")
    if len(set(got)) != 2:
        raise PlannerError("MD08_APPROVAL_INSTRUMENTS_DUP")


def target_span_for_depth(depth: TargetDepth, target_end: date) -> tuple[date, date]:
    if depth not in DEPTH_CALENDAR_DAYS:
        raise PlannerError("MD08_DEPTH_UNSUPPORTED")
    if not isinstance(target_end, date) or isinstance(target_end, datetime):
        raise PlannerError("MD08_INVALID_DATE")
    days = DEPTH_CALENDAR_DAYS[depth]
    start = target_end - timedelta(days=days - 1)
    return start, target_end


def plan_contiguous_windows(target_start: date, target_end: date) -> tuple[CalendarWindow, ...]:
    """Oldest-first contiguous inclusive windows; no gaps, no overlaps, ≤100 days."""
    inclusive_calendar_days(target_start, target_end)
    windows: list[CalendarWindow] = []
    cursor_end = target_end
    while cursor_end >= target_start:
        cursor_start = max(target_start, cursor_end - timedelta(days=MAX_SPAN_DELTA_DAYS))
        windows.append(assert_fetch_daily_window(cursor_start, cursor_end))
        if cursor_start == target_start:
            break
        cursor_end = cursor_start - timedelta(days=1)
    ordered = tuple(reversed(windows))
    _assert_window_coverage(target_start, target_end, ordered)
    return ordered


def _assert_window_coverage(
    target_start: date, target_end: date, windows: Sequence[CalendarWindow],
) -> None:
    if not windows:
        raise PlannerError("MD08_WINDOWS_EMPTY")
    if windows[0].start != target_start or windows[-1].end != target_end:
        raise PlannerError("MD08_WINDOWS_BOUNDARY_MISMATCH")
    seen: set[tuple[date, date]] = set()
    expected = target_start
    for window in windows:
        key = (window.start, window.end)
        if key in seen:
            raise PlannerError("MD08_WINDOWS_DUPLICATE")
        seen.add(key)
        if window.start != expected:
            raise PlannerError("MD08_WINDOWS_GAP_OR_OVERLAP")
        if window.inclusive_days > MAX_INCLUSIVE_CALENDAR_DAYS:
            raise PlannerError("MD08_WINDOW_EXCEEDS_APP_CALENDAR_LIMIT")
        expected = window.end + timedelta(days=1)
    if expected != target_end + timedelta(days=1):
        raise PlannerError("MD08_WINDOWS_INCOMPLETE")


def plan_instrument(
    market: str,
    symbol: str,
    *,
    target_end: date,
    depth: TargetDepth,
    approval: PilotApproval,
) -> InstrumentPlan:
    """Build a fixed-span plan. 3Y/5Y and non-pilot symbols require future approval types."""
    mkt = _require_market(market)
    validate_pilot_approval(approval)
    if depth != "1Y":
        raise PlannerError("MD08_DEPTH_REQUIRES_SEPARATE_APPROVAL")
    if (mkt, symbol) not in PILOT_INSTRUMENTS:
        raise PlannerError("MD08_INSTRUMENT_OUTSIDE_APPROVAL")
    if (mkt, symbol) not in {(a, b) for a, b in approval.approved_instruments}:
        raise PlannerError("MD08_INSTRUMENT_OUTSIDE_APPROVAL")
    start, end = target_span_for_depth(depth, target_end)
    windows = plan_contiguous_windows(start, end)
    return InstrumentPlan(
        market=mkt,
        symbol=symbol,
        target_depth=depth,
        target_start=start,
        target_end=end,
        windows=windows,
        planning_window_estimate=PLANNING_WINDOWS_ESTIMATE[depth],
        kr_official_max_rows_per_call=100 if mkt == "KR" else None,
    )


def md06_collection_window_open(market: str, now: datetime) -> bool:
    """Tue–Sat market-local 06:00–12:00 heuristic (not exchange-calendar proof)."""
    mkt = _require_market(market)
    local = _require_aware(now).astimezone(ZoneInfo(ZONES[mkt]))
    return local.weekday() in MD06_WINDOW_WEEKDAYS and (
        MD06_WINDOW_START_HOUR <= local.hour < MD06_WINDOW_END_HOUR
    )


def md06_timer_fire_at(market: str, local_day: date) -> datetime:
    """Scheduled systemd fire instant in market-local TZ (DST-aware)."""
    mkt = _require_market(market)
    if not isinstance(local_day, date) or isinstance(local_day, datetime):
        raise PlannerError("MD08_INVALID_DATE")
    return datetime(
        local_day.year, local_day.month, local_day.day,
        MD06_TIMER_LOCAL_HOUR, 0, 0,
        tzinfo=ZoneInfo(ZONES[mkt]),
    )


def _validate_schedule(item: Md06ScheduleInput, expected: Market) -> None:
    if not isinstance(item, Md06ScheduleInput) or item.market != expected:
        raise PlannerError("MD08_SCHEDULE_INPUT_INVALID")
    if item.schedule_clarity not in ("KNOWN", "UNCLEAR"):
        raise PlannerError("MD08_SCHEDULE_INPUT_INVALID")
    if item.schedule_clarity == "UNCLEAR":
        raise PlannerError("MD08_MD06_SCHEDULE_UNCLEAR")
    if type(item.in_collection_window) is not bool \
            or type(item.timer_active) is not bool \
            or type(item.collector_lock_held) is not bool:
        raise PlannerError("MD08_SCHEDULE_INPUT_INVALID")
    if type(item.active_target_count) is not int or isinstance(item.active_target_count, bool) \
            or item.active_target_count < 0:
        raise PlannerError("MD08_MD06_TARGET_COUNT_INVALID")
    if item.active_target_count > MD06_MAX_TARGETS:
        raise PlannerError("MD08_MD06_TARGET_COUNT_EXCEEDS_MAX")
    if item.next_timer_fire_at is not None:
        _require_aware(item.next_timer_fire_at)


def _md06_busy(sched: Md06ScheduleInput) -> str | None:
    if sched.collector_lock_held:
        return "MD08_MD06_LOCK_HELD"
    if sched.timer_active:
        return "MD08_MD06_TIMER_ACTIVE"
    if sched.in_collection_window:
        return "MD08_MD06_WINDOW_OPEN"
    return None


def reserve_md08_budget(ledger: BudgetLedgerInput) -> BudgetReservation:
    """Dynamic reservation: ledger + both markets' MD06 + token headroom.

    effective_cap = min(shared_cap, 40)
    spendable = max(effective_cap − used − reserved, 0)
    Shared cap 60 never lets MD08 rolling total exceed 40; used ≥ 40 → pause.
    """
    if not isinstance(ledger, BudgetLedgerInput):
        raise PlannerError("MD08_BUDGET_INPUT_INVALID")
    if ledger.request_cap not in (AUTO_REQUEST_CAP, MANUAL_REQUEST_CAP):
        raise PlannerError("MD08_REQUEST_CAP_INVALID")
    if type(ledger.used_requests_24h) is not int or isinstance(ledger.used_requests_24h, bool) \
            or ledger.used_requests_24h < 0:
        raise PlannerError("MD08_LEDGER_USED_INVALID")
    if ledger.used_requests_24h > ledger.request_cap:
        raise PlannerError("MD08_LEDGER_USED_EXCEEDS_CAP")
    if type(ledger.token_may_need_new_issue) is not bool \
            or type(ledger.token_usable_cached) is not bool \
            or type(ledger.token_new_issue_approved) is not bool:
        raise PlannerError("MD08_BUDGET_INPUT_INVALID")
    _validate_schedule(ledger.md06_kr, "KR")
    _validate_schedule(ledger.md06_us, "US")

    effective_cap = min(ledger.request_cap, MD08_SPEND_CAP)
    if effective_cap != MD08_SPEND_CAP and ledger.request_cap == MANUAL_REQUEST_CAP:
        # Manual shared ceiling 60 is observable, but MD08 effective stays 40.
        pass
    if type(effective_cap) is not int or effective_cap != min(ledger.request_cap, 40):
        raise PlannerError("MD08_BUDGET_INPUT_INVALID")

    reserved_md06 = 0
    for sched in (ledger.md06_kr, ledger.md06_us):
        if sched.in_collection_window or sched.timer_active or sched.collector_lock_held:
            reserved_md06 += sched.active_target_count
        elif sched.next_timer_fire_at is not None and sched.active_target_count > 0:
            reserved_md06 += sched.active_target_count

    pause = None
    if ledger.used_requests_24h >= MD08_SPEND_CAP:
        pause = "MD08_USED_AT_OR_ABOVE_SPEND_CAP"
        reserved_token = 0
        reserved_total = reserved_md06
        spendable = 0
        return BudgetReservation(
            request_cap=ledger.request_cap,
            effective_cap=effective_cap,
            used_requests_24h=ledger.used_requests_24h,
            reserved_md06_slots=reserved_md06,
            reserved_token_slots=reserved_token,
            reserved_total=reserved_total,
            spendable_for_md08=0,
            pause_reason=pause,
        )

    if not ledger.token_usable_cached and not ledger.token_new_issue_approved:
        reserved_token = 2
        pause = "MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED"
    elif ledger.token_may_need_new_issue or not ledger.token_usable_cached:
        if not ledger.token_new_issue_approved:
            reserved_token = 2
            pause = "MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED"
        else:
            reserved_token = 2
    elif ledger.token_usable_cached and reserved_md06 > 0:
        reserved_token = 0
    else:
        reserved_token = 1

    reserved_total = reserved_md06 + reserved_token
    # Forbid interpreting shared cap 60 as room to exceed MD08 rolling 40.
    spendable = max(effective_cap - ledger.used_requests_24h - reserved_total, 0)
    if spendable + ledger.used_requests_24h > MD08_SPEND_CAP:
        raise PlannerError("MD08_SPEND_CAP_INVARIANT")
    if pause is None and spendable <= 0:
        pause = "MD08_BUDGET_RESERVATION_SHORTFALL"
    elif pause is not None:
        spendable = 0
    return BudgetReservation(
        request_cap=ledger.request_cap,
        effective_cap=effective_cap,
        used_requests_24h=ledger.used_requests_24h,
        reserved_md06_slots=reserved_md06,
        reserved_token_slots=reserved_token,
        reserved_total=reserved_total,
        spendable_for_md08=spendable,
        pause_reason=pause,
    )


def allow_md08_for_market(
    market: str,
    now: datetime,
    *,
    schedule: Md06ScheduleInput,
    md06_kr: Md06ScheduleInput,
    md06_us: Md06ScheduleInput,
    budget: BudgetReservation,
) -> AllowToRunDecision:
    """Deny if either market's MD06 window/service/lock is active or unclear.

    Planner allowed=True is not MD08C execution approval; real mutual exclusion
    remains a separate MD08C requirement.
    """
    mkt = _require_market(market)
    _require_aware(now)
    # Fail closed on unclear before any allow=true.
    _validate_schedule(md06_kr, "KR")
    _validate_schedule(md06_us, "US")
    _validate_schedule(schedule, mkt)
    if schedule.market != mkt:
        raise PlannerError("MD08_SCHEDULE_INPUT_INVALID")

    for peer in (md06_kr, md06_us):
        busy = _md06_busy(peer)
        if busy is not None:
            return AllowToRunDecision(market=mkt, allowed=False, reason_code=busy)
        if peer.market == mkt and md06_collection_window_open(mkt, now):
            return AllowToRunDecision(
                market=mkt, allowed=False, reason_code="MD08_MD06_WINDOW_OPEN",
            )
    if budget.pause_reason is not None or budget.spendable_for_md08 <= 0:
        return AllowToRunDecision(
            market=mkt, allowed=False,
            reason_code=budget.pause_reason or "MD08_BUDGET_RESERVATION_SHORTFALL",
        )
    return AllowToRunDecision(market=mkt, allowed=True, reason_code=None)


def classify_provider_reply_coverage(
    *,
    market: str,
    window: CalendarWindow,
    returned_row_count: int,
) -> tuple[str, bool]:
    """Separate processing possibility from coverage proof. Never marks COMPLETE."""
    _require_market(market)
    assert_fetch_daily_window(window.start, window.end)
    if type(returned_row_count) is not int or returned_row_count < 0:
        raise PlannerError("MD08_ROW_COUNT_INVALID")
    if returned_row_count == 0:
        return "UNVERIFIED_COVERAGE_EMPTY", False
    # Weekday upper bound inside the calendar window (heuristic, not holidays).
    weekday_upper = sum(
        1 for offset in range(window.inclusive_days)
        if (window.start + timedelta(days=offset)).weekday() < 5
    )
    if returned_row_count < weekday_upper:
        return "UNVERIFIED_COVERAGE_SHORT", False
    if market == "KR" and returned_row_count == 100 and window.inclusive_days > 1:
        # Exactly 100 KR rows may be row-cap truncation, not full coverage.
        return "UNVERIFIED_COVERAGE_KR_ROW_CAP_AMBIGUOUS", False
    if returned_row_count > 200:
        raise PlannerError("MD08_ROW_COUNT_EXCEEDS_APP_DEFENSIVE_LIMIT")
    # Even a "full weekday" reply does not prove exchange-calendar completeness.
    return "PROCESSING_CANDIDATE_COVERAGE_UNVERIFIED", False
