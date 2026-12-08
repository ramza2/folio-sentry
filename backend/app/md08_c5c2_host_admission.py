"""MD08C5-C2 read-only host admission and bounded worker budget (offline).

No Docker execution, timer changes, refresh writes, or lock acquisition here.
The caller must hold the common launcher flock across admission and (future)
the supervised run. The host clock must be shared with the container before
a real monotonic deadline can be used. Not an activation authorization.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
import time
from typing import Callable
from zoneinfo import ZoneInfo

from app.md08_c4b_oneshot import (
    DEFAULT_OBSERVATION_MAX_AGE,
    KILL_WAIT_SEC,
    MAX_RUN_BUDGET_SECONDS,
    TERM_GRACE_SEC,
    LinkedOpsSnapshot,
    MountPlan,
    OneshotError,
    assert_linked_snapshot_allows_worker,
    load_linked_ops_snapshot,
    snapshot_digest,
    validate_mount_plan,
)
from app.md08_execution_safety import MD06_HEADROOM_SECONDS
from app.md08_long_history_planner import md06_collection_window_open
from app.md08_md06_observation_writer import (
    BACKUP_IMMINENT_HORIZON,
    SystemctlShowFn,
    observe_backup_guard,
    observe_unit_pair,
)

ENV_HOST_DEADLINE_MONOTONIC = "FOLIOSENTRY_MD08_C5C2_HOST_DEADLINE_MONOTONIC"
HOST_ADMISSION_MAX_SECONDS = 12.0
MIN_OBSERVATION_START_HEADROOM_SECONDS = 10.0
CLEANUP_RESERVE_SECONDS = TERM_GRACE_SEC + KILL_WAIT_SEC + 10.0


@dataclass(frozen=True, slots=True)
class HostAdmission:
    snapshot: LinkedOpsSnapshot
    deadline_monotonic: float
    elapsed_seconds: float


def validate_run_budget(value: float) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise OneshotError("MD08_C5C2_RUN_BUDGET_INVALID")
    if not CLEANUP_RESERVE_SECONDS < value <= MAX_RUN_BUDGET_SECONDS:
        raise OneshotError("MD08_C5C2_RUN_BUDGET_INVALID")
    return float(value)


def bounded_worker_timeout(
    *, requested: float, deadline_monotonic: float, now_monotonic: float,
) -> float:
    if not all(type(x) in (int, float) and math.isfinite(x)
               for x in (requested, deadline_monotonic, now_monotonic)):
        raise OneshotError("MD08_C5C2_RUN_BUDGET_INVALID")
    remaining = deadline_monotonic - now_monotonic - CLEANUP_RESERVE_SECONDS
    if requested <= 0 or remaining <= 0:
        raise OneshotError("MD08_C5C2_WORKER_BUDGET_EXHAUSTED")
    return min(float(requested), remaining)


def _aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise OneshotError("MD08_C5C2_CLOCK_INVALID")
    return value


def _matches_facts(block: object, facts) -> bool:
    if not isinstance(block, dict):
        return False
    try:
        raw_fire = block["next_fire_at"]
        fire = None if raw_fire is None else _aware(datetime.fromisoformat(raw_fire))
        return (
            block["clarity"] == facts.clarity == "KNOWN"
            and type(block["timer_active"]) is bool
            and block["timer_active"] == facts.timer_active
            and type(block["service_active"]) is bool
            and block["service_active"] == facts.service_active
            and block["unit_file_state"] == facts.unit_file_state
            and fire == facts.next_fire_at
        )
    except (KeyError, TypeError, ValueError, OneshotError):
        return False


def validate_host_admission(
    *,
    mounts: MountPlan,
    run_budget_seconds: float,
    show: SystemctlShowFn,
    wall_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    mono_clock: Callable[[], float] = time.monotonic,
    outer_deadline_monotonic: float | None = None,
) -> HostAdmission:
    """Read real KR/US/backup units after caller's common flock acquisition.

    No refresh is triggered or postponed. A changed or insufficiently fresh
    linked snapshot stops admission; a later owner invocation can replan.
    The direct observations and final link check are not atomic with systemd.
    """
    budget = validate_run_budget(run_budget_seconds)
    started = mono_clock()
    if type(started) not in (int, float) or not math.isfinite(started):
        raise OneshotError("MD08_C5C2_CLOCK_INVALID")
    deadline = started + budget
    if outer_deadline_monotonic is not None:
        if (type(outer_deadline_monotonic) not in (int, float)
                or not math.isfinite(outer_deadline_monotonic)):
            raise OneshotError("MD08_C5C2_HOST_DEADLINE_INVALID")
        deadline = min(deadline, outer_deadline_monotonic)
        bounded_worker_timeout(requested=1.0, deadline_monotonic=deadline, now_monotonic=started)
    first = _aware(wall_clock())
    validated = validate_mount_plan(mounts)
    snap = load_linked_ops_snapshot(
        projection_dir=validated.host_md06_ro,
        kis_shared_dir=validated.host_kis_shared, now=first,
    )
    assert_linked_snapshot_allows_worker(snap, now=first, run_budget_seconds=budget)
    facts = {
        market: observe_unit_pair(market, show=show, now=first)
        for market in ("KR", "US")
    }
    facts["backup"] = observe_backup_guard(show=show, now=first)
    last = _aware(wall_clock())
    elapsed = mono_clock() - started
    wall_elapsed = (last - first).total_seconds()
    if (not math.isfinite(elapsed) or not 0 <= elapsed <= HOST_ADMISSION_MAX_SECONDS
            or wall_elapsed < 0 or abs(wall_elapsed - elapsed) > 2.0):
        raise OneshotError("MD08_C5C2_HOST_ADMISSION_DEADLINE")
    data = json.loads(snap.observation_raw)
    for name, fact in facts.items():
        if not _matches_facts(data.get(name), fact):
            raise OneshotError("MD08_C5C2_HOST_SNAPSHOT_MISMATCH")
        # Real ops requires all existing timers enabled, active and known.
        # Do not infer safety from disabled/missing schedule configuration.
        if (fact.unit_file_state != "enabled" or not fact.timer_active
                or fact.service_active or fact.next_fire_at is None):
            raise OneshotError("MD08_C5C2_HOST_PRIORITY_BLOCKED")
        horizon = (BACKUP_IMMINENT_HORIZON if name == "backup"
                   else timedelta(seconds=MD06_HEADROOM_SECONDS))
        if fact.next_fire_at - last <= horizon:
            raise OneshotError("MD08_C5C2_HOST_PRIORITY_BLOCKED")
    for market in ("KR", "US"):
        if md06_collection_window_open(market, first) or md06_collection_window_open(market, last):
            raise OneshotError("MD08_MD06_WINDOW_OPEN")
        # The 06:00 collection window starts before the 07:00 timer.
        # Check the future boundary as well as the current open window.
        zone = ZoneInfo("Asia/Seoul" if market == "KR" else "America/New_York")
        local = last.astimezone(zone)
        for offset in range(8):
            day = local.date() + timedelta(days=offset)
            start = datetime(day.year, day.month, day.day, 6, tzinfo=zone)
            if day.weekday() in (1, 2, 3, 4, 5) and start > last:
                if (start - last).total_seconds() <= MD06_HEADROOM_SECONDS:
                    raise OneshotError("MD08_C5C2_HOST_PRIORITY_BLOCKED")
                break
    # Keep startup headroom; the worker still checks freshness and the bound
    # digest at every request. This does not reserve the whole refresh period.
    if (last - snap.observation_written_at >
            DEFAULT_OBSERVATION_MAX_AGE - timedelta(seconds=MIN_OBSERVATION_START_HEADROOM_SECONDS)):
        raise OneshotError("MD08_C5C2_OBSERVATION_START_HEADROOM")
    current = load_linked_ops_snapshot(
        projection_dir=validated.host_md06_ro,
        kis_shared_dir=validated.host_kis_shared, now=last,
    )
    if snapshot_digest(current) != snapshot_digest(snap) or current.ops_link != snap.ops_link:
        raise OneshotError("MD08_C5C2_HOST_SNAPSHOT_CHANGED")
    assert_linked_snapshot_allows_worker(current, now=last, run_budget_seconds=budget)
    validate_mount_plan(validated)
    finished = mono_clock()
    if not math.isfinite(finished) or finished < started or finished - started > HOST_ADMISSION_MAX_SECONDS:
        raise OneshotError("MD08_C5C2_HOST_ADMISSION_DEADLINE")
    bounded_worker_timeout(
        requested=1.0, deadline_monotonic=deadline, now_monotonic=finished,
    )
    return HostAdmission(
        snapshot=current, deadline_monotonic=deadline,
        elapsed_seconds=finished - started,
    )
