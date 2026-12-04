"""MD08C4-A: host MD06 systemd observation writer (stdlib-only / injectable).

Reads ``systemctl --user show`` for collect KR/US timer+service and backup
guard. Writes ``md06-host-observation.json``. Never invents NextElapse for
enabled timers. Supports numeric usec and human ``NextElapseRealtime`` forms.
No SQLAlchemy / network / Docker imports — runnable from host Python.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
from typing import Callable, Literal, Mapping
from zoneinfo import ZoneInfo

from app.md08_long_history_planner import md06_timer_fire_at

POLICY_VERSION = "MD08C4A_OBS_WRITER_V2"
HOST_OBSERVATION_FILENAME = "md06-host-observation.json"
HOST_OBSERVATION_SCHEMA = "MD08C3_MD06_OBS_FILE_V1"
TIMER_UNITS = {
    "KR": "foliosentry-collect-kr.timer",
    "US": "foliosentry-collect-us.timer",
}
SERVICE_UNITS = {
    "KR": "foliosentry-collect@KR.service",
    "US": "foliosentry-collect@US.service",
}
BACKUP_TIMER = "foliosentry-backup.timer"
BACKUP_SERVICE = "foliosentry-backup.service"
SHOW_PROPERTIES = (
    "Id",
    "ActiveState",
    "SubState",
    "UnitFileState",
    "NextElapseUSecRealtime",
    "NextElapseRealtime",
)
# Backup within this horizon blocks MD08 start (C4-A). Pre-HTTP re-check = C4-B/C5.
BACKUP_IMMINENT_HORIZON = timedelta(minutes=5)
_SYSTEMD_USEC_RE = re.compile(r"^[0-9]+$")
# Example: "Tue 2026-12-01 07:00:00 KST"
_HUMAN_ELAPSE_RE = re.compile(
    r"^[A-Za-z]{3}\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\s+([A-Za-z0-9_/+-]+)$"
)
_TZ_ALIASES = {
    "KST": "Asia/Seoul",
    "UTC": "UTC",
    "GMT": "UTC",
    "EST": "America/New_York",
    "EDT": "America/New_York",
    "CST": "America/Chicago",
    "CDT": "America/Chicago",
    "MST": "America/Denver",
    "MDT": "America/Denver",
    "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles",
}
_REQUIRED_KEYS = ("Id", "ActiveState", "SubState", "UnitFileState")
# Known systemd ActiveState values only. Anything else → UNCLEAR.
_KNOWN_ACTIVE_STATES = frozenset({
    "active",
    "inactive",
    "activating",
    "deactivating",
    "failed",
    "reloading",
})
# Conservative SubState allow-list for timer/service units we observe.
# Unlisted combinations fail closed as UNCLEAR (MiniPC matrix = C4-C/D).
_KNOWN_SUB_STATES = frozenset({
    "dead",
    "running",
    "waiting",
    "elapsed",
    "exited",
    "failed",
    "start",
    "stop",
    "auto-restart",
    "reload",
    "listening",
    "plugged",
    "mounted",
    "active",
    "abandoned",
})


class ObservationWriterError(RuntimeError):
    """Fixed error code only."""


SystemctlShowFn = Callable[[str], Mapping[str, str]]


@dataclass(frozen=True, slots=True)
class SystemdTimerFacts:
    market: Literal["KR", "US"]
    timer_active: bool
    service_active: bool
    next_fire_at: datetime | None
    unit_file_state: str
    observed_at: datetime
    clarity: Literal["KNOWN", "UNCLEAR"] = "KNOWN"


@dataclass(frozen=True, slots=True)
class BackupGuardSnapshot:
    timer_active: bool
    service_active: bool
    unit_file_state: str
    next_fire_at: datetime | None
    observed_at: datetime
    clarity: Literal["KNOWN", "UNCLEAR"]
    imminent: bool


@dataclass(frozen=True, slots=True)
class ObservationWriteResult:
    path: Path
    written_at: datetime
    kr: SystemdTimerFacts
    us: SystemdTimerFacts
    backup: BackupGuardSnapshot
    backup_priority_blocked: bool


def parse_systemctl_show(text: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in text.splitlines():
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        props[key] = value
    return props


def default_systemctl_show(unit: str) -> Mapping[str, str]:
    cmd = [
        "systemctl", "--user", "show", unit,
        "--property=" + ",".join(SHOW_PROPERTIES),
        "--no-page",
    ]
    try:
        completed = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ObservationWriterError("MD08_C4A_SYSTEMCTL_FAILED") from exc
    if completed.returncode != 0:
        raise ObservationWriterError("MD08_C4A_SYSTEMCTL_FAILED")
    return parse_systemctl_show(completed.stdout or "")


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ObservationWriterError("MD08_C4A_INVALID_CLOCK")
    return now


def _active(state: str) -> bool:
    return state in {"active", "activating", "reloading"}


def _known_state_pair(active: str, sub: str) -> bool:
    return active in _KNOWN_ACTIVE_STATES and sub in _KNOWN_SUB_STATES


def _unclear_facts(market: Literal["KR", "US"], now: datetime) -> SystemdTimerFacts:
    return SystemdTimerFacts(
        market=market,
        timer_active=False,
        service_active=False,
        next_fire_at=None,
        unit_file_state="unknown",
        observed_at=now,
        clarity="UNCLEAR",
    )


def _resolve_zone(label: str) -> ZoneInfo:
    name = _TZ_ALIASES.get(label, label)
    try:
        return ZoneInfo(name)
    except Exception as exc:
        raise ObservationWriterError("MD08_C4A_NEXT_ELAPSE_TZ_INVALID") from exc


def parse_next_elapse_value(raw: str, *, now: datetime) -> datetime | None:
    """Parse systemd NextElapseUSecRealtime or NextElapseRealtime forms."""
    value = (raw or "").strip()
    if not value or value.lower() in {"0", "n/a", "na", "infinity", "-"}:
        return None
    if _SYSTEMD_USEC_RE.fullmatch(value):
        usec = int(value)
        if usec <= 0:
            return None
        fire = datetime.fromtimestamp(usec / 1_000_000, tz=timezone.utc)
    else:
        match = _HUMAN_ELAPSE_RE.fullmatch(value)
        if match is None:
            raise ObservationWriterError("MD08_C4A_NEXT_ELAPSE_INVALID")
        day, clock, tz_label = match.groups()
        zone = _resolve_zone(tz_label)
        try:
            local = datetime.fromisoformat(f"{day}T{clock}")
        except ValueError as exc:
            raise ObservationWriterError("MD08_C4A_NEXT_ELAPSE_INVALID") from exc
        fire = local.replace(tzinfo=zone).astimezone(timezone.utc)
    if fire <= now:
        raise ObservationWriterError("MD08_C4A_NEXT_ELAPSE_NOT_FUTURE")
    return fire


def validate_observed_next_fire(
    market: Literal["KR", "US"],
    now: datetime,
    next_fire: datetime,
) -> datetime:
    fire = _require_aware(next_fire)
    now_a = _require_aware(now)
    if fire <= now_a:
        raise ObservationWriterError("MD08_C4A_NEXT_FIRE_NOT_FUTURE")
    local = fire.astimezone(
        ZoneInfo("Asia/Seoul" if market == "KR" else "America/New_York")
    )
    if local.weekday() not in (1, 2, 3, 4, 5) or local.hour != 7 or local.minute != 0:
        raise ObservationWriterError("MD08_C4A_NEXT_FIRE_INVALID")
    expected = md06_timer_fire_at(market, local.date())
    if fire != expected:
        raise ObservationWriterError("MD08_C4A_NEXT_FIRE_MISMATCH")
    return fire


def _require_unit_props(
    props: Mapping[str, str],
    *,
    expected_id: str,
) -> tuple[str, str, str, str]:
    missing = [k for k in _REQUIRED_KEYS if k not in props or str(props.get(k, "")).strip() == ""]
    if missing:
        raise ObservationWriterError("MD08_C4A_SYSTEMCTL_PROPS_MISSING")
    unit_id = str(props["Id"]).strip()
    active = str(props["ActiveState"]).strip()
    sub = str(props["SubState"]).strip()
    unit_file = str(props["UnitFileState"]).strip()
    if unit_id != expected_id:
        raise ObservationWriterError("MD08_C4A_SYSTEMCTL_ID_MISMATCH")
    if active in {"", "unknown"} or sub in {"", "unknown"}:
        raise ObservationWriterError("MD08_C4A_SYSTEMCTL_STATE_UNKNOWN")
    if unit_file in {"", "unknown"}:
        raise ObservationWriterError("MD08_C4A_SYSTEMCTL_STATE_UNKNOWN")
    if not _known_state_pair(active, sub):
        raise ObservationWriterError("MD08_C4A_SYSTEMCTL_STATE_UNCLEAR")
    return unit_id, active, sub, unit_file


def _resolve_next_fire_from_props(
    props: Mapping[str, str],
    *,
    now: datetime,
) -> datetime | None:
    # Prefer usec when present and parseable; else human realtime form.
    usec_raw = str(props.get("NextElapseUSecRealtime", "")).strip()
    human_raw = str(props.get("NextElapseRealtime", "")).strip()
    if usec_raw:
        try:
            return parse_next_elapse_value(usec_raw, now=now)
        except ObservationWriterError:
            # Fall through to human form when usec is non-numeric garbage.
            if not human_raw:
                raise
    if human_raw:
        return parse_next_elapse_value(human_raw, now=now)
    return None


def observe_unit_pair(
    market: Literal["KR", "US"],
    *,
    show: SystemctlShowFn,
    now: datetime,
    validate_fire: bool = True,
) -> SystemdTimerFacts:
    now_a = _require_aware(now)
    timer_name = TIMER_UNITS[market]
    service_name = SERVICE_UNITS[market]
    try:
        timer = dict(show(timer_name))
        service = dict(show(service_name))
        _tid, timer_active_s, _tsub, unit_file_state = _require_unit_props(
            timer, expected_id=timer_name,
        )
        _sid, service_active_s, _ssub, _sfile = _require_unit_props(
            service, expected_id=service_name,
        )
    except ObservationWriterError:
        return _unclear_facts(market, now_a)
    except Exception:
        return _unclear_facts(market, now_a)

    if unit_file_state not in {"enabled", "disabled", "static"}:
        return _unclear_facts(market, now_a)

    timer_active = _active(timer_active_s)
    service_active = _active(service_active_s)
    try:
        next_fire = _resolve_next_fire_from_props(timer, now=now_a)
        if next_fire is not None and validate_fire:
            next_fire = validate_observed_next_fire(market, now_a, next_fire)
    except ObservationWriterError:
        return _unclear_facts(market, now_a)

    # C4-A: enabled/active timer without real next-fire → UNCLEAR (never invent).
    if next_fire is None and (
        unit_file_state == "enabled" or timer_active or service_active
    ):
        return _unclear_facts(market, now_a)

    return SystemdTimerFacts(
        market=market,
        timer_active=timer_active,
        service_active=service_active,
        next_fire_at=next_fire,
        unit_file_state=unit_file_state,
        observed_at=now_a,
        clarity="KNOWN",
    )


def observe_backup_guard(
    *,
    show: SystemctlShowFn,
    now: datetime,
    imminent_horizon: timedelta = BACKUP_IMMINENT_HORIZON,
) -> BackupGuardSnapshot:
    now_a = _require_aware(now)
    try:
        timer = dict(show(BACKUP_TIMER))
        service = dict(show(BACKUP_SERVICE))
        _tid, timer_active_s, _tsub, unit_file_state = _require_unit_props(
            timer, expected_id=BACKUP_TIMER,
        )
        _sid, service_active_s, _ssub, _sfile = _require_unit_props(
            service, expected_id=BACKUP_SERVICE,
        )
    except ObservationWriterError:
        return BackupGuardSnapshot(
            timer_active=False,
            service_active=False,
            unit_file_state="unknown",
            next_fire_at=None,
            observed_at=now_a,
            clarity="UNCLEAR",
            imminent=False,
        )
    except Exception:
        return BackupGuardSnapshot(
            timer_active=False,
            service_active=False,
            unit_file_state="unknown",
            next_fire_at=None,
            observed_at=now_a,
            clarity="UNCLEAR",
            imminent=False,
        )

    if unit_file_state not in {"enabled", "disabled", "static"}:
        return BackupGuardSnapshot(
            timer_active=False,
            service_active=False,
            unit_file_state="unknown",
            next_fire_at=None,
            observed_at=now_a,
            clarity="UNCLEAR",
            imminent=False,
        )

    timer_active = _active(timer_active_s)
    service_active = _active(service_active_s)
    try:
        next_fire = _resolve_next_fire_from_props(timer, now=now_a)
    except ObservationWriterError:
        return BackupGuardSnapshot(
            timer_active=timer_active,
            service_active=service_active,
            unit_file_state="unknown",
            next_fire_at=None,
            observed_at=now_a,
            clarity="UNCLEAR",
            imminent=False,
        )

    imminent = False
    if next_fire is not None:
        delta = next_fire - now_a
        imminent = timedelta(0) < delta <= imminent_horizon
    # Enabled backup timer with no next fire → unknown schedule → UNCLEAR.
    if unit_file_state == "enabled" and next_fire is None and not service_active:
        return BackupGuardSnapshot(
            timer_active=timer_active,
            service_active=service_active,
            unit_file_state=unit_file_state,
            next_fire_at=None,
            observed_at=now_a,
            clarity="UNCLEAR",
            imminent=False,
        )
    return BackupGuardSnapshot(
        timer_active=timer_active,
        service_active=service_active,
        unit_file_state=unit_file_state,
        next_fire_at=next_fire,
        observed_at=now_a,
        clarity="KNOWN",
        imminent=imminent,
    )


def backup_blocks_md08(backup: BackupGuardSnapshot) -> bool:
    """Missing/unknown/running/imminent backup → block MD08 start."""
    if backup.clarity == "UNCLEAR":
        return True
    if backup.service_active:
        return True
    if backup.imminent:
        return True
    return False


def assert_backup_observation_allows(
    raw: bytes, *, now: datetime, max_age: timedelta = timedelta(seconds=60),
) -> None:
    """Re-evaluate backup priority using the same linked bytes, at current time.

    A prior 'not imminent' boolean is insufficient: time can enter the
    five-minute guard while the observation is still fresh. Missing, malformed,
    stale, active, or overdue backup facts must not authorize an MD08 request.
    No systemctl/socket or new lock is accessed from the collector.
    """
    code = "MD08_C5C_BACKUP_OBSERVATION_BLOCKED"
    now_a = _require_aware(now)
    try:
        if len(raw) > 16_384:
            raise ValueError
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("schema") != HOST_OBSERVATION_SCHEMA:
            raise ValueError
        block = data["backup"]
        if not isinstance(block, dict) or block.get("clarity") != "KNOWN":
            raise ValueError
        for key in ("timer_active", "service_active", "imminent"):
            if type(block.get(key)) is not bool:
                raise ValueError
        if block["service_active"] or block["imminent"]:
            raise ValueError
        observed = _require_aware(datetime.fromisoformat(block["observed_at"]))
        if not timedelta(0) <= now_a - observed <= max_age:
            raise ValueError
        unit = block.get("unit_file_state")
        if unit not in ("enabled", "disabled", "static"):
            raise ValueError
        if unit == "disabled" and block["timer_active"]:
            raise ValueError
        next_raw = block["next_fire_at"]
        if next_raw is None:
            if unit == "enabled" or block["timer_active"]:
                raise ValueError
        else:
            fire = _require_aware(datetime.fromisoformat(next_raw))
            if fire - now_a <= BACKUP_IMMINENT_HORIZON:
                raise ValueError
    except (ValueError, TypeError, KeyError, UnicodeError, ObservationWriterError) as exc:
        raise ObservationWriterError(code) from exc


def _apply_backup_priority(
    facts: SystemdTimerFacts,
    backup: BackupGuardSnapshot,
) -> SystemdTimerFacts:
    if backup_blocks_md08(backup):
        return _unclear_facts(facts.market, facts.observed_at)
    return facts


def _private(info: os.stat_result, kind, mode: int) -> bool:
    return (
        kind(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == mode
    )


def write_observation_file(
    path: Path,
    *,
    kr: SystemdTimerFacts,
    us: SystemdTimerFacts,
    written_at: datetime,
    backup: BackupGuardSnapshot | None = None,
) -> Path:
    """Atomic 0600 write; stdlib-only (no sqlalchemy path)."""
    if not isinstance(path, Path) or not path.is_absolute():
        raise ObservationWriterError("MD08_C4A_OBS_PATH_INVALID")
    written = _require_aware(written_at)
    if kr.market != "KR" or us.market != "US":
        raise ObservationWriterError("MD08_C4A_OBS_FILE_MARKET_MISMATCH")
    parent = path.parent
    try:
        info = parent.lstat()
    except OSError as exc:
        raise ObservationWriterError("MD08_C3_STATE_PATH_MISSING") from exc
    if stat.S_ISLNK(info.st_mode) or not _private(info, stat.S_ISDIR, 0o700):
        raise ObservationWriterError("MD08_C3_STATE_PERMS_INVALID")

    def facts_dict(facts: SystemdTimerFacts) -> dict[str, object]:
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

    payload = {
        "schema": HOST_OBSERVATION_SCHEMA,
        "written_at": written.isoformat(),
        "KR": facts_dict(kr),
        "US": facts_dict(us),
    }
    if backup is not None:
        payload["backup"] = {
            "timer_active": backup.timer_active,
            "service_active": backup.service_active,
            "unit_file_state": backup.unit_file_state,
            "next_fire_at": (
                backup.next_fire_at.isoformat() if backup.next_fire_at is not None else None
            ),
            "observed_at": backup.observed_at.isoformat(),
            "clarity": backup.clarity,
            "imminent": backup.imminent,
        }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(raw) > 16_384:
        raise ObservationWriterError("MD08_C3_OBS_FILE_TOO_LARGE")
    tmp = parent / f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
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


def invalidate_observation_file(kis_shared_dir: Path) -> None:
    """Remove observation so stale KNOWN facts cannot authorize collection."""
    path = Path(kis_shared_dir) / HOST_OBSERVATION_FILENAME
    try:
        if path.exists() or path.is_symlink():
            os.unlink(path)
    except OSError as exc:
        raise ObservationWriterError("MD08_C4A_OBS_INVALIDATE_FAILED") from exc


def write_observation_from_systemctl(
    kis_shared_dir: Path,
    *,
    show: SystemctlShowFn | None = None,
    now: datetime | None = None,
    validate_fire: bool = True,
) -> ObservationWriteResult:
    written_at = _require_aware(now or datetime.now(timezone.utc))
    runner = show or default_systemctl_show
    backup = observe_backup_guard(show=runner, now=written_at)
    kr = observe_unit_pair("KR", show=runner, now=written_at, validate_fire=validate_fire)
    us = observe_unit_pair("US", show=runner, now=written_at, validate_fire=validate_fire)
    blocked = backup_blocks_md08(backup)
    if blocked:
        kr = _apply_backup_priority(kr, backup)
        us = _apply_backup_priority(us, backup)
    path = Path(kis_shared_dir) / HOST_OBSERVATION_FILENAME
    write_observation_file(path, kr=kr, us=us, written_at=written_at, backup=backup)
    return ObservationWriteResult(
        path=path,
        written_at=written_at,
        kr=kr,
        us=us,
        backup=backup,
        backup_priority_blocked=blocked,
    )


__all__ = (
    "BACKUP_IMMINENT_HORIZON",
    "BACKUP_SERVICE",
    "BACKUP_TIMER",
    "HOST_OBSERVATION_FILENAME",
    "HOST_OBSERVATION_SCHEMA",
    "POLICY_VERSION",
    "SERVICE_UNITS",
    "SHOW_PROPERTIES",
    "TIMER_UNITS",
    "BackupGuardSnapshot",
    "ObservationWriteResult",
    "ObservationWriterError",
    "SystemctlShowFn",
    "SystemdTimerFacts",
    "backup_blocks_md08",
    "default_systemctl_show",
    "invalidate_observation_file",
    "observe_backup_guard",
    "observe_unit_pair",
    "parse_next_elapse_value",
    "parse_systemctl_show",
    "validate_observed_next_fire",
    "write_observation_file",
    "write_observation_from_systemctl",
)
