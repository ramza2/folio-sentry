"""MD08C3: real MD06 KR/US schedule / timer / window observation adapter.

Reads private schedule + last-status files, optional systemd timer facts, and
recomputes market-local windows with TZ/DST. Missing/stale/unclear → fail
closed (UNCLEAR). Own MD08 lock is never reported as MD06 running.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import stat
from typing import Callable, Literal
from zoneinfo import ZoneInfo

from app.md08_execution_safety import MD06_COLLECTOR_LOCK, observe_md06_schedule
from app.md08_long_history_planner import (
    MD06_MAX_TARGETS,
    Md06ScheduleInput,
    md06_timer_fire_at,
)

POLICY_VERSION = "MD08C3_MD06_OBSERVE_V1"
DEFAULT_STATUS_MAX_AGE = timedelta(hours=36)
SCHEDULE_KEYS = frozenset({"enabled", "allow_new_token", "backend_image"})


class Md06ObservationError(RuntimeError):
    """Fixed error code only."""


@dataclass(frozen=True, slots=True)
class SystemdTimerFacts:
    """Injected or host-observed timer/service facts (no secrets)."""

    market: Literal["KR", "US"]
    timer_active: bool
    service_active: bool
    next_fire_at: datetime | None
    unit_file_state: str  # enabled|disabled|static|unknown
    observed_at: datetime
    clarity: Literal["KNOWN", "UNCLEAR"] = "KNOWN"


@dataclass(frozen=True, slots=True)
class Md06StatusSnapshot:
    market: Literal["KR", "US"]
    recorded_at: datetime
    status: str
    fresh: bool


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise Md06ObservationError("MD08_C3_INVALID_CLOCK")
    return now


def _private(info: os.stat_result, kind, mode: int) -> bool:
    return (
        kind(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == mode
    )


def validate_shared_state_directory(directory: Path) -> Path:
    """Require absolute 0700 owner-only directory (KIS/MD06 shared state)."""
    if not isinstance(directory, Path):
        raise Md06ObservationError("MD08_C3_STATE_PATH_INVALID")
    if not directory.is_absolute():
        raise Md06ObservationError("MD08_C3_STATE_PATH_NOT_ABSOLUTE")
    try:
        info = directory.lstat()
    except OSError as exc:
        raise Md06ObservationError("MD08_C3_STATE_PATH_MISSING") from exc
    if stat.S_ISLNK(info.st_mode):
        raise Md06ObservationError("MD08_C3_STATE_PATH_SYMLINK")
    if not _private(info, stat.S_ISDIR, 0o700):
        raise Md06ObservationError("MD08_C3_STATE_PERMS_INVALID")
    return directory


def read_md06_schedule_config(directory: Path) -> dict[str, object]:
    validate_shared_state_directory(directory)
    path = directory / "md06-schedule.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Md06ObservationError("MD08_C3_SCHEDULE_MISSING") from exc
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not _private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
                raise Md06ObservationError("MD08_C3_SCHEDULE_PERMS_INVALID")
            if info.st_size > 4096:
                raise Md06ObservationError("MD08_C3_SCHEDULE_TOO_LARGE")
            try:
                data = json.load(stream)
            except (ValueError, UnicodeError) as exc:
                raise Md06ObservationError("MD08_C3_SCHEDULE_INVALID") from exc
    except Md06ObservationError:
        raise
    if not isinstance(data, dict) or set(data.keys()) != SCHEDULE_KEYS:
        raise Md06ObservationError("MD08_C3_SCHEDULE_INVALID")
    if type(data["enabled"]) is not bool or type(data["allow_new_token"]) is not bool:
        raise Md06ObservationError("MD08_C3_SCHEDULE_INVALID")
    if not isinstance(data["backend_image"], str) or not data["backend_image"]:
        raise Md06ObservationError("MD08_C3_SCHEDULE_INVALID")
    return data


def read_md06_last_status(
    directory: Path,
    market: Literal["KR", "US"],
    *,
    now: datetime,
    max_age: timedelta = DEFAULT_STATUS_MAX_AGE,
) -> Md06StatusSnapshot | None:
    validate_shared_state_directory(directory)
    _require_aware(now)
    path = directory / f"md06-last-{market}.json"
    if not path.exists():
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not _private(info, stat.S_ISREG, 0o600):
            raise Md06ObservationError("MD08_C3_STATUS_PERMS_INVALID")
        try:
            data = json.load(stream)
        except (ValueError, UnicodeError) as exc:
            raise Md06ObservationError("MD08_C3_STATUS_INVALID") from exc
    if not isinstance(data, dict):
        raise Md06ObservationError("MD08_C3_STATUS_INVALID")
    recorded_raw = data.get("recorded_at")
    status = data.get("status")
    if not isinstance(recorded_raw, str) or not isinstance(status, str):
        raise Md06ObservationError("MD08_C3_STATUS_INVALID")
    try:
        recorded = datetime.fromisoformat(recorded_raw)
    except ValueError as exc:
        raise Md06ObservationError("MD08_C3_STATUS_INVALID") from exc
    if recorded.tzinfo is None or recorded.utcoffset() is None:
        raise Md06ObservationError("MD08_C3_STATUS_INVALID")
    age = _require_aware(now) - recorded
    fresh = timedelta(0) <= age <= max_age
    return Md06StatusSnapshot(
        market=market, recorded_at=recorded, status=status, fresh=fresh,
    )


def probe_md06_collector_lock_held_by_other(
    directory: Path,
    *,
    self_holds_lock: bool,
) -> bool:
    """Return True only when another process holds md06-collector.lock.

    When MD08 itself holds the lock (``self_holds_lock=True``), always False —
    never treat own lock as MD06 running.
    """
    if self_holds_lock:
        return False
    validate_shared_state_directory(directory)
    path = directory / MD06_COLLECTOR_LOCK
    if not path.exists():
        return False
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def next_scheduled_fire(
    market: Literal["KR", "US"], now: datetime,
) -> datetime:
    """Next Tue–Sat market-local 07:00 after ``now`` (DST-aware)."""
    local_now = _require_aware(now).astimezone(
        ZoneInfo("Asia/Seoul" if market == "KR" else "America/New_York")
    )
    day = local_now.date()
    for offset in range(0, 8):
        candidate_day = day.fromordinal(day.toordinal() + offset)
        fire = md06_timer_fire_at(market, candidate_day)
        if fire.weekday() not in (1, 2, 3, 4, 5):  # Tue-Sat
            continue
        if fire > local_now:
            return fire
    raise Md06ObservationError("MD08_C3_NEXT_FIRE_UNAVAILABLE")


class Md06RealtimeScheduleProvider:
    """Build dual-market ScheduleProvider inputs from real host observations.

    Synthetic tests inject ``timer_facts`` / clocks. Ops path uses host files.
    """

    def __init__(
        self,
        state_directory: Path,
        *,
        timer_facts: Callable[[], tuple[SystemdTimerFacts, SystemdTimerFacts]] | None = None,
        active_target_counts: Callable[[], tuple[int, int]] | None = None,
        self_holds_lock: Callable[[], bool] | None = None,
        now: Callable[[], datetime] | None = None,
        require_schedule_config: bool = True,
        status_max_age: timedelta = DEFAULT_STATUS_MAX_AGE,
    ):
        self._dir = validate_shared_state_directory(state_directory)
        self._timer_facts = timer_facts
        self._targets = active_target_counts or (lambda: (0, 0))
        self._self_holds = self_holds_lock or (lambda: False)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._require_config = bool(require_schedule_config)
        self._max_age = status_max_age

    def _unclear(self, market: Literal["KR", "US"], now: datetime) -> Md06ScheduleInput:
        return observe_md06_schedule(
            market, now,
            timer_active=False,
            collector_lock_held=False,
            active_target_count=0,
            schedule_clarity="UNCLEAR",
            next_timer_fire_at=None,
        )

    def observe(self) -> tuple[Md06ScheduleInput, Md06ScheduleInput]:
        now = _require_aware(self._now())
        try:
            if self._require_config:
                read_md06_schedule_config(self._dir)
        except Md06ObservationError:
            return self._unclear("KR", now), self._unclear("US", now)

        try:
            kr_targets, us_targets = self._targets()
            if type(kr_targets) is not int or type(us_targets) is not int:
                raise Md06ObservationError("MD08_C3_TARGET_COUNT_INVALID")
            if kr_targets < 0 or us_targets < 0:
                raise Md06ObservationError("MD08_C3_TARGET_COUNT_INVALID")
            if kr_targets > MD06_MAX_TARGETS or us_targets > MD06_MAX_TARGETS:
                raise Md06ObservationError("MD08_C3_TARGET_COUNT_EXCEEDS_MAX")
        except Md06ObservationError:
            return self._unclear("KR", now), self._unclear("US", now)

        lock_held = probe_md06_collector_lock_held_by_other(
            self._dir, self_holds_lock=bool(self._self_holds()),
        )

        if self._timer_facts is None:
            # Without injectable/host facts, window is still computable but
            # timer/service clarity is UNCLEAR → fail closed.
            return self._unclear("KR", now), self._unclear("US", now)

        try:
            kr_facts, us_facts = self._timer_facts()
        except Exception:
            return self._unclear("KR", now), self._unclear("US", now)

        def one(
            market: Literal["KR", "US"],
            facts: SystemdTimerFacts,
            targets: int,
        ) -> Md06ScheduleInput:
            if facts.market != market or facts.clarity == "UNCLEAR":
                return self._unclear(market, now)
            age = now - _require_aware(facts.observed_at)
            if age < timedelta(0) or age > self._max_age:
                return self._unclear(market, now)
            # Stale last-status (if present) also fail-closed.
            try:
                snap = read_md06_last_status(
                    self._dir, market, now=now, max_age=self._max_age,
                )
            except Md06ObservationError:
                return self._unclear(market, now)
            if snap is not None and not snap.fresh:
                return self._unclear(market, now)
            timer_active = bool(facts.timer_active or facts.service_active)
            next_fire = facts.next_fire_at
            if next_fire is None:
                try:
                    next_fire = next_scheduled_fire(market, now)
                except Md06ObservationError:
                    return self._unclear(market, now)
            return observe_md06_schedule(
                market, now,
                timer_active=timer_active,
                collector_lock_held=lock_held,
                active_target_count=targets,
                schedule_clarity="KNOWN",
                next_timer_fire_at=next_fire,
            )

        return one("KR", kr_facts, kr_targets), one("US", us_facts, us_targets)

    def __call__(self) -> tuple[Md06ScheduleInput, Md06ScheduleInput]:
        return self.observe()


def synthetic_quiet_facts(
    now: datetime,
    *,
    kr_timer: bool = False,
    us_timer: bool = False,
) -> tuple[SystemdTimerFacts, SystemdTimerFacts]:
    """Test helper: KNOWN quiet timers with DST-aware next fire."""
    now = _require_aware(now)
    return (
        SystemdTimerFacts(
            market="KR",
            timer_active=kr_timer,
            service_active=False,
            next_fire_at=next_scheduled_fire("KR", now),
            unit_file_state="enabled" if kr_timer else "disabled",
            observed_at=now,
            clarity="KNOWN",
        ),
        SystemdTimerFacts(
            market="US",
            timer_active=us_timer,
            service_active=False,
            next_fire_at=next_scheduled_fire("US", now),
            unit_file_state="enabled" if us_timer else "disabled",
            observed_at=now,
            clarity="KNOWN",
        ),
    )


__all__ = (
    "DEFAULT_STATUS_MAX_AGE",
    "POLICY_VERSION",
    "Md06ObservationError",
    "Md06RealtimeScheduleProvider",
    "Md06StatusSnapshot",
    "SystemdTimerFacts",
    "next_scheduled_fire",
    "probe_md06_collector_lock_held_by_other",
    "read_md06_last_status",
    "read_md06_schedule_config",
    "synthetic_quiet_facts",
    "validate_shared_state_directory",
)
