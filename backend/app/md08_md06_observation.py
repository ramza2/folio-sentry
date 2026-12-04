"""MD08C3: real MD06 KR/US schedule / timer / window observation adapter.

Reads private schedule + last-status files, optional systemd timer facts, and
recomputes market-local windows with TZ/DST. Missing/stale/unclear/disabled →
fail closed (UNCLEAR).

Distinctions:
- Real-time observation freshness (timer facts) is separate from last-status age
  (default 36h).
- ``timer unit enabled`` ≠ ``service currently running``.
  ScheduleInput.timer_active is set **only** when the collect service is active.
  Enabled timers contribute via next_timer_fire_at reservation, not timer_active.
- Own MD08 lock is never reported as MD06 running.

Host↔container delivery of systemd facts remains a separate MiniPC read-only
verification (not claimed PASS by this module alone).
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

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.md08_execution_safety import MD06_COLLECTOR_LOCK, observe_md06_schedule
from app.md08_long_history_planner import (
    MD06_MAX_TARGETS,
    Md06ScheduleInput,
    md06_timer_fire_at,
)
from app.portfolio_models import Instrument, TrackedInstrument

POLICY_VERSION = "MD08C3_MD06_OBSERVE_V3"
DEFAULT_STATUS_MAX_AGE = timedelta(hours=36)
# Real-time timer/service observation must be fresh (seconds), not 36h.
DEFAULT_OBSERVATION_MAX_AGE = timedelta(seconds=60)
SCHEDULE_KEYS = frozenset({"enabled", "allow_new_token", "backend_image"})
# Host→container delivery reuses the existing private MD06 state directory.
HOST_OBSERVATION_FILENAME = "md06-host-observation.json"
HOST_OBSERVATION_SCHEMA = "MD08C3_MD06_OBS_FILE_V1"
ENV_MD06_OBSERVATION_FILE = "FOLIOSENTRY_MD08_MD06_OBSERVATION_FILE"


class Md06ObservationError(RuntimeError):
    """Fixed error code only."""


@dataclass(frozen=True, slots=True)
class SystemdTimerFacts:
    """Injected or host-observed timer/service facts (no secrets)."""

    market: Literal["KR", "US"]
    timer_active: bool  # systemd timer unit ActiveState=active (enabled schedule)
    service_active: bool  # collect@.service currently running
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
    local_now = _require_aware(now).astimezone(
        ZoneInfo("Asia/Seoul" if market == "KR" else "America/New_York")
    )
    day = local_now.date()
    for offset in range(0, 8):
        candidate_day = day.fromordinal(day.toordinal() + offset)
        fire = md06_timer_fire_at(market, candidate_day)
        if fire.weekday() not in (1, 2, 3, 4, 5):
            continue
        if fire > local_now:
            return fire
    raise Md06ObservationError("MD08_C3_NEXT_FIRE_UNAVAILABLE")


def validate_next_fire(
    market: Literal["KR", "US"],
    now: datetime,
    next_fire: datetime,
) -> datetime:
    """Reject past/naive/wrong-TZ fires; must match Tue–Sat 07:00 market-local."""
    fire = _require_aware(next_fire)
    now_a = _require_aware(now)
    if fire <= now_a:
        raise Md06ObservationError("MD08_C3_NEXT_FIRE_NOT_FUTURE")
    local = fire.astimezone(
        ZoneInfo("Asia/Seoul" if market == "KR" else "America/New_York")
    )
    if local.weekday() not in (1, 2, 3, 4, 5) or local.hour != 7 or local.minute != 0:
        raise Md06ObservationError("MD08_C3_NEXT_FIRE_INVALID")
    expected = md06_timer_fire_at(market, local.date())
    if fire != expected:
        raise Md06ObservationError("MD08_C3_NEXT_FIRE_MISMATCH")
    return fire


def count_active_tracked_targets(
    session_factory: Callable[[], Session],
) -> tuple[int, int]:
    """DB active tracked instrument counts for KR/US (MD06 target pressure)."""
    session = session_factory()
    try:
        rows = session.execute(
            select(Instrument.market, func.count())
            .join(TrackedInstrument, TrackedInstrument.instrument_id == Instrument.id)
            .where(Instrument.active.is_(True))
            .group_by(Instrument.market)
        ).all()
        counts = {"KR": 0, "US": 0}
        for market, count in rows:
            if market in counts:
                counts[market] = int(count)
        kr, us = counts["KR"], counts["US"]
        if kr > MD06_MAX_TARGETS or us > MD06_MAX_TARGETS:
            raise Md06ObservationError("MD08_C3_TARGET_COUNT_EXCEEDS_MAX")
        return kr, us
    finally:
        session.close()


def _facts_to_dict(facts: SystemdTimerFacts) -> dict[str, object]:
    return {
        "market": facts.market,
        "timer_active": facts.timer_active,
        "service_active": facts.service_active,
        "next_fire_at": (
            facts.next_fire_at.isoformat() if facts.next_fire_at is not None else None
        ),
        "unit_file_state": facts.unit_file_state,
        "observed_at": facts.observed_at.isoformat(),
        "clarity": facts.clarity,
    }


def _facts_from_dict(data: object, *, market: Literal["KR", "US"]) -> SystemdTimerFacts:
    if not isinstance(data, dict):
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    if data.get("market") != market:
        raise Md06ObservationError("MD08_C3_OBS_FILE_MARKET_MISMATCH")
    clarity = data.get("clarity")
    if clarity not in ("KNOWN", "UNCLEAR"):
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    unit = data.get("unit_file_state")
    if not isinstance(unit, str):
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    for key in ("timer_active", "service_active"):
        if type(data.get(key)) is not bool:
            raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    observed_raw = data.get("observed_at")
    if not isinstance(observed_raw, str):
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    try:
        observed = datetime.fromisoformat(observed_raw)
    except ValueError as exc:
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID") from exc
    if observed.tzinfo is None or observed.utcoffset() is None:
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    next_raw = data.get("next_fire_at")
    next_fire: datetime | None
    if next_raw is None:
        next_fire = None
    elif isinstance(next_raw, str):
        try:
            next_fire = datetime.fromisoformat(next_raw)
        except ValueError as exc:
            raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID") from exc
        if next_fire.tzinfo is None or next_fire.utcoffset() is None:
            raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    else:
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    return SystemdTimerFacts(
        market=market,
        timer_active=bool(data["timer_active"]),
        service_active=bool(data["service_active"]),
        next_fire_at=next_fire,
        unit_file_state=unit,
        observed_at=observed,
        clarity=clarity,  # type: ignore[arg-type]
    )


def write_md06_host_observation_file(
    path: Path,
    *,
    kr: SystemdTimerFacts,
    us: SystemdTimerFacts,
    written_at: datetime,
) -> Path:
    """Atomically write dual-market observation into a private 0600 file."""
    if not isinstance(path, Path) or not path.is_absolute():
        raise Md06ObservationError("MD08_C3_OBS_PATH_INVALID")
    written = _require_aware(written_at)
    if kr.market != "KR" or us.market != "US":
        raise Md06ObservationError("MD08_C3_OBS_FILE_MARKET_MISMATCH")
    parent = path.parent
    validate_shared_state_directory(parent)
    payload = {
        "schema": HOST_OBSERVATION_SCHEMA,
        "written_at": written.isoformat(),
        "KR": _facts_to_dict(kr),
        "US": _facts_to_dict(us),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(raw) > 16_384:
        raise Md06ObservationError("MD08_C3_OBS_FILE_TOO_LARGE")
    tmp = parent / f".{path.name}.tmp.{os.getpid()}"
    fd = os.open(
        tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def read_md06_host_observation_file(
    path: Path,
    *,
    now: datetime,
    max_age: timedelta = DEFAULT_OBSERVATION_MAX_AGE,
) -> tuple[SystemdTimerFacts, SystemdTimerFacts]:
    """Read host-delivered observation; freshness/perms/both markets required."""
    if not isinstance(path, Path) or not path.is_absolute():
        raise Md06ObservationError("MD08_C3_OBS_PATH_INVALID")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Md06ObservationError("MD08_C3_OBS_FILE_MISSING") from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not _private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
            raise Md06ObservationError("MD08_C3_OBS_FILE_PERMS_INVALID")
        if info.st_size > 16_384:
            raise Md06ObservationError("MD08_C3_OBS_FILE_TOO_LARGE")
        raw = stream.read(16_385)
    return timer_facts_from_observation_bytes(raw, now=now, max_age=max_age)


def timer_facts_from_observation_bytes(
    raw: bytes,
    *,
    now: datetime,
    max_age: timedelta = DEFAULT_OBSERVATION_MAX_AGE,
) -> tuple[SystemdTimerFacts, SystemdTimerFacts]:
    """Parse exactly the observation bytes already validated by the caller."""
    now_a = _require_aware(now)
    if len(raw) > 16_384:
        raise Md06ObservationError("MD08_C3_OBS_FILE_TOO_LARGE")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID") from exc
    if not isinstance(data, dict) or data.get("schema") != HOST_OBSERVATION_SCHEMA:
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    written_raw = data.get("written_at")
    if not isinstance(written_raw, str):
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    try:
        written = datetime.fromisoformat(written_raw)
    except ValueError as exc:
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID") from exc
    if written.tzinfo is None or written.utcoffset() is None:
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    age = now_a - written
    if age < timedelta(0) or age > max_age:
        raise Md06ObservationError("MD08_C3_OBS_FILE_STALE")
    if "KR" not in data or "US" not in data:
        raise Md06ObservationError("MD08_C3_OBS_FILE_MARKETS_INCOMPLETE")
    kr = _facts_from_dict(data["KR"], market="KR")
    us = _facts_from_dict(data["US"], market="US")
    # Per-market observed_at must also be fresh.
    for facts in (kr, us):
        f_age = now_a - _require_aware(facts.observed_at)
        if f_age < timedelta(0) or f_age > max_age:
            raise Md06ObservationError("MD08_C3_OBS_FILE_STALE")
    return kr, us


def resolve_host_observation_path(state_directory: Path) -> Path:
    """Default path inside the existing private MD06 state directory."""
    override = os.environ.get(ENV_MD06_OBSERVATION_FILE, "").strip()
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise Md06ObservationError("MD08_C3_OBS_PATH_INVALID")
        return path
    return validate_shared_state_directory(state_directory) / HOST_OBSERVATION_FILENAME


def load_timer_facts_from_host_delivery(
    state_directory: Path,
    *,
    now: datetime,
    max_age: timedelta = DEFAULT_OBSERVATION_MAX_AGE,
) -> tuple[SystemdTimerFacts, SystemdTimerFacts]:
    path = resolve_host_observation_path(state_directory)
    return read_md06_host_observation_file(path, now=now, max_age=max_age)


def peek_host_observation_written_at(state_directory: Path) -> datetime:
    """Read observation written_at only (for ops-link matching)."""
    path = resolve_host_observation_path(state_directory)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Md06ObservationError("MD08_C3_OBS_FILE_MISSING") from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not _private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
            raise Md06ObservationError("MD08_C3_OBS_FILE_PERMS_INVALID")
        try:
            data = json.load(stream)
        except (ValueError, UnicodeError) as exc:
            raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID") from exc
    if not isinstance(data, dict) or data.get("schema") != HOST_OBSERVATION_SCHEMA:
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    written_raw = data.get("written_at")
    if not isinstance(written_raw, str):
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    try:
        written = datetime.fromisoformat(written_raw)
    except ValueError as exc:
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID") from exc
    if written.tzinfo is None or written.utcoffset() is None:
        raise Md06ObservationError("MD08_C3_OBS_FILE_INVALID")
    return written


def status_snapshot_from_bytes(
    raw: bytes,
    market: Literal["KR", "US"],
    *,
    now: datetime,
    max_age: timedelta = DEFAULT_STATUS_MAX_AGE,
) -> Md06StatusSnapshot:
    """Parse last-status from an already-validated generation payload."""
    now_a = _require_aware(now)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise Md06ObservationError("MD08_C3_STATUS_INVALID") from exc
    if not isinstance(data, dict):
        raise Md06ObservationError("MD08_C3_STATUS_INVALID")
    if "market" in data and data.get("market") != market:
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
    age = now_a - recorded
    fresh = timedelta(0) <= age <= max_age
    return Md06StatusSnapshot(
        market=market, recorded_at=recorded, status=status, fresh=fresh,
    )


def schedule_config_from_bytes(raw: bytes) -> dict[str, object]:
    """Parse schedule JSON from an already-validated generation payload."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise Md06ObservationError("MD08_C3_SCHEDULE_INVALID") from exc
    if not isinstance(data, dict) or set(data.keys()) != SCHEDULE_KEYS:
        raise Md06ObservationError("MD08_C3_SCHEDULE_INVALID")
    if type(data["enabled"]) is not bool or type(data["allow_new_token"]) is not bool:
        raise Md06ObservationError("MD08_C3_SCHEDULE_INVALID")
    if not isinstance(data["backend_image"], str) or not data["backend_image"]:
        raise Md06ObservationError("MD08_C3_SCHEDULE_INVALID")
    return data


class Md06RealtimeScheduleProvider:
    """Build dual-market ScheduleProvider inputs from real host observations.

    ``state_directory`` is the lock/marker/observation root (``/run/kis-state``).
    ``schedule_directory`` is the RO projection root (``/run/md06-ro``) holding
    schedule + last-status only. When omitted, schedule files are read from the
    same state directory (legacy single-root tests).
    """

    def __init__(
        self,
        state_directory: Path,
        *,
        schedule_directory: Path | None = None,
        timer_facts: Callable[[], tuple[SystemdTimerFacts, SystemdTimerFacts]] | None = None,
        active_target_counts: Callable[[], tuple[int, int]] | None = None,
        self_holds_lock: Callable[[], bool] | None = None,
        now: Callable[[], datetime] | None = None,
        require_schedule_config: bool = True,
        require_split_roots: bool = False,
        status_max_age: timedelta = DEFAULT_STATUS_MAX_AGE,
        observation_max_age: timedelta = DEFAULT_OBSERVATION_MAX_AGE,
        expected_snapshot_digest: str | None = None,
    ):
        self._dir = validate_shared_state_directory(state_directory)
        if schedule_directory is None:
            self._schedule_dir = self._dir
            self._split_schedule = False
        else:
            self._schedule_dir = validate_shared_state_directory(schedule_directory)
            self._split_schedule = True
        if require_split_roots:
            if self._schedule_dir.resolve() == self._dir.resolve():
                raise Md06ObservationError("MD08_C4A_SPLIT_ROOTS_REQUIRED")
        self._targets = active_target_counts or (lambda: (0, 0))
        self._self_holds = self_holds_lock or (lambda: False)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._require_config = bool(require_schedule_config)
        self._status_max_age = status_max_age
        self._observation_max_age = observation_max_age
        # Default ops provider: host-delivered observation file in lock/state dir.
        self._require_ops_link = False
        if timer_facts is None:
            def _from_host() -> tuple[SystemdTimerFacts, SystemdTimerFacts]:
                return load_timer_facts_from_host_delivery(
                    self._dir,
                    now=self._now(),
                    max_age=self._observation_max_age,
                )
            self._timer_facts = _from_host
            self._require_ops_link = bool(self._split_schedule)
        else:
            self._timer_facts = timer_facts
        self._expected_snapshot_digest = expected_snapshot_digest
        if expected_snapshot_digest is not None:
            if (
                not self._require_ops_link
                or not self._require_config
                or len(expected_snapshot_digest) != 64
                or any(c not in "0123456789abcdef" for c in expected_snapshot_digest)
            ):
                raise Md06ObservationError("MD08_C5B_BOUND_PROVIDER_INVALID")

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
        generation_payloads: dict[str, bytes] | None = None
        linked_facts: tuple[SystemdTimerFacts, SystemdTimerFacts] | None = None
        linked_snapshot = None
        # A bound worker revalidates the same digest on every observation.
        # Never mix a verified generation with a later observation file read.
        if self._split_schedule and self._require_config:
            from app.md08_md06_ro_projection import (
                Md06RoProjectionError,
                read_projection_generation,
            )
            try:
                if self._require_ops_link:
                    from app.md08_c4b_oneshot import (
                        OneshotError,
                        load_linked_ops_snapshot,
                        snapshot_digest,
                    )
                    # The linked snapshot contract uses the canonical observation
                    # path; an override must not redirect a bound reader.
                    if resolve_host_observation_path(self._dir) != self._dir / HOST_OBSERVATION_FILENAME:
                        return self._unclear("KR", now), self._unclear("US", now)
                    try:
                        snapshot = load_linked_ops_snapshot(
                            projection_dir=self._schedule_dir,
                            kis_shared_dir=self._dir,
                            now=now,
                            observation_max_age=self._observation_max_age,
                        )
                    except OneshotError:
                        return self._unclear("KR", now), self._unclear("US", now)
                    if (
                        self._expected_snapshot_digest is not None
                        and snapshot_digest(snapshot) != self._expected_snapshot_digest
                    ):
                        return self._unclear("KR", now), self._unclear("US", now)
                    generation_payloads = {
                        "md06-schedule.json": snapshot.schedule_payload,
                        "md06-last-KR.json": snapshot.last_kr_payload,
                        "md06-last-US.json": snapshot.last_us_payload,
                    }
                    linked_facts = timer_facts_from_observation_bytes(
                        snapshot.observation_raw, now=now,
                        max_age=self._observation_max_age,
                    )
                    from app.md08_md06_observation_writer import (
                        ObservationWriterError,
                        assert_backup_observation_allows,
                    )
                    try:
                        assert_backup_observation_allows(
                            snapshot.observation_raw, now=now,
                            max_age=self._observation_max_age,
                        )
                    except ObservationWriterError:
                        return self._unclear("KR", now), self._unclear("US", now)
                    linked_snapshot = snapshot
                else:
                    # Explicit injected facts keep the existing test contract.
                    generation = read_projection_generation(self._schedule_dir, now=now)
                    generation_payloads = dict(generation.payloads)
            except (Md06RoProjectionError, Md06ObservationError, OSError):
                return self._unclear("KR", now), self._unclear("US", now)
        try:
            if self._require_config:
                if generation_payloads is not None:
                    cfg = schedule_config_from_bytes(
                        generation_payloads["md06-schedule.json"],
                    )
                else:
                    cfg = read_md06_schedule_config(self._schedule_dir)
                # Disabled MD06 schedule config → fail closed (not "quiet allow").
                if cfg["enabled"] is not True:
                    return self._unclear("KR", now), self._unclear("US", now)
        except Md06ObservationError:
            return self._unclear("KR", now), self._unclear("US", now)

        try:
            kr_targets, us_targets = self._targets()
            if type(kr_targets) is not int or type(us_targets) is not int:
                raise Md06ObservationError("MD08_C3_TARGET_COUNT_INVALID")
            if isinstance(kr_targets, bool) or isinstance(us_targets, bool):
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
            return self._unclear("KR", now), self._unclear("US", now)

        try:
            kr_facts, us_facts = (
                linked_facts if linked_facts is not None else self._timer_facts()
            )
        except Exception:
            return self._unclear("KR", now), self._unclear("US", now)

        def one(
            market: Literal["KR", "US"],
            facts: SystemdTimerFacts,
            targets: int,
        ) -> Md06ScheduleInput:
            if facts.market != market or facts.clarity == "UNCLEAR":
                return self._unclear(market, now)
            if facts.unit_file_state not in ("enabled", "disabled", "static"):
                return self._unclear(market, now)
            # Real-time observation freshness (separate from last-status 36h).
            age = now - _require_aware(facts.observed_at)
            if age < timedelta(0) or age > self._observation_max_age:
                return self._unclear(market, now)
            # Last-status freshness is independent (36h). Stale → fail closed.
            try:
                if generation_payloads is not None:
                    snap = status_snapshot_from_bytes(
                        generation_payloads[f"md06-last-{market}.json"],
                        market,
                        now=now,
                        max_age=self._status_max_age,
                    )
                else:
                    snap = read_md06_last_status(
                        self._schedule_dir, market, now=now, max_age=self._status_max_age,
                    )
            except Md06ObservationError:
                return self._unclear(market, now)
            if snap is not None and not snap.fresh:
                return self._unclear(market, now)

            # timer unit enabled ≠ service running.
            # ScheduleInput.timer_active := service currently executing only.
            service_running = bool(facts.service_active)
            next_fire = facts.next_fire_at
            if facts.unit_file_state == "disabled" and not service_running:
                # Disabled timer and idle service: still KNOWN with no next fire
                # pressure only when targets==0; otherwise unclear for safety.
                if targets > 0 and next_fire is None:
                    return self._unclear(market, now)
            # C4-A real observation path: never invent next-fire for enabled timers.
            if next_fire is None and (facts.timer_active or facts.unit_file_state == "enabled"):
                return self._unclear(market, now)
            if next_fire is not None:
                try:
                    next_fire = validate_next_fire(market, now, next_fire)
                except Md06ObservationError:
                    return self._unclear(market, now)

            return observe_md06_schedule(
                market, now,
                timer_active=service_running,
                collector_lock_held=lock_held,
                active_target_count=targets,
                schedule_clarity="KNOWN",
                next_timer_fire_at=next_fire,
            )

        result = one("KR", kr_facts, kr_targets), one("US", us_facts, us_targets)
        if linked_snapshot is not None:
            # Publisher invalidates the old link before changing any payloads.
            # Detect refresh during target-count/lock/status evaluation without
            # substituting later-generation facts into this result.
            from app.md08_md06_ops_refresh import OpsRefreshError, read_ops_link

            try:
                final_now = _require_aware(self._now())
                assert_backup_observation_allows(
                    linked_snapshot.observation_raw, now=final_now,
                    max_age=self._observation_max_age,
                )
                # Revalidate freshness at the end of evaluation as well.
                timer_facts_from_observation_bytes(
                    linked_snapshot.observation_raw, now=final_now,
                    max_age=self._observation_max_age,
                )
                if read_ops_link(self._dir) != linked_snapshot.ops_link:
                    return self._unclear("KR", final_now), self._unclear("US", final_now)
            except (OpsRefreshError, OSError, ObservationWriterError, Md06ObservationError):
                return self._unclear("KR", now), self._unclear("US", now)
        return result

    def __call__(self) -> tuple[Md06ScheduleInput, Md06ScheduleInput]:
        return self.observe()


def synthetic_quiet_facts(
    now: datetime,
    *,
    kr_service: bool = False,
    us_service: bool = False,
    kr_timer_enabled: bool = False,
    us_timer_enabled: bool = False,
) -> tuple[SystemdTimerFacts, SystemdTimerFacts]:
    """Test helper: KNOWN facts. timer_active flag here = unit ActiveState."""
    now = _require_aware(now)
    return (
        SystemdTimerFacts(
            market="KR",
            timer_active=kr_timer_enabled,
            service_active=kr_service,
            next_fire_at=next_scheduled_fire("KR", now) if kr_timer_enabled else None,
            unit_file_state="enabled" if kr_timer_enabled else "disabled",
            observed_at=now,
            clarity="KNOWN",
        ),
        SystemdTimerFacts(
            market="US",
            timer_active=us_timer_enabled,
            service_active=us_service,
            next_fire_at=next_scheduled_fire("US", now) if us_timer_enabled else None,
            unit_file_state="enabled" if us_timer_enabled else "disabled",
            observed_at=now,
            clarity="KNOWN",
        ),
    )


__all__ = (
    "DEFAULT_OBSERVATION_MAX_AGE",
    "DEFAULT_STATUS_MAX_AGE",
    "ENV_MD06_OBSERVATION_FILE",
    "HOST_OBSERVATION_FILENAME",
    "HOST_OBSERVATION_SCHEMA",
    "POLICY_VERSION",
    "Md06ObservationError",
    "Md06RealtimeScheduleProvider",
    "Md06StatusSnapshot",
    "SystemdTimerFacts",
    "count_active_tracked_targets",
    "load_timer_facts_from_host_delivery",
    "next_scheduled_fire",
    "peek_host_observation_written_at",
    "probe_md06_collector_lock_held_by_other",
    "read_md06_host_observation_file",
    "read_md06_last_status",
    "read_md06_schedule_config",
    "resolve_host_observation_path",
    "schedule_config_from_bytes",
    "status_snapshot_from_bytes",
    "synthetic_quiet_facts",
    "validate_next_fire",
    "validate_shared_state_directory",
    "write_md06_host_observation_file",
)
