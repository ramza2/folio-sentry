"""MD08C4-A: host MD06 systemd observation writer (offline / injectable).

Reads ``systemctl --user show`` properties for collect KR/US timer+service and
optional backup guard. Writes ``md06-host-observation.json`` via the existing
atomic file helper. Never invents NextElapse; parse failures → UNCLEAR.
Does not install or enable systemd units.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import subprocess
from typing import Callable, Literal, Mapping

from app.md08_md06_observation import (
    HOST_OBSERVATION_FILENAME,
    SystemdTimerFacts,
    validate_next_fire,
    write_md06_host_observation_file,
    Md06ObservationError,
)

POLICY_VERSION = "MD08C4A_OBS_WRITER_V1"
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
)
_SYSTEMD_USEC_RE = re.compile(r"^[0-9]+$")


class ObservationWriterError(RuntimeError):
    """Fixed error code only."""


SystemctlShowFn = Callable[[str], Mapping[str, str]]


@dataclass(frozen=True, slots=True)
class BackupGuardSnapshot:
    timer_active: bool
    service_active: bool
    unit_file_state: str
    observed_at: datetime
    clarity: Literal["KNOWN", "UNCLEAR"]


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


def _parse_next_elapse_usec(raw: str, *, now: datetime) -> datetime | None:
    value = (raw or "").strip()
    if not value or value in {"0", "n/a", "N/A", "infinity"}:
        return None
    if not _SYSTEMD_USEC_RE.fullmatch(value):
        raise ObservationWriterError("MD08_C4A_NEXT_ELAPSE_INVALID")
    usec = int(value)
    if usec <= 0:
        return None
    # systemd realtime usec since UNIX epoch.
    fire = datetime.fromtimestamp(usec / 1_000_000, tz=timezone.utc)
    if fire <= now:
        raise ObservationWriterError("MD08_C4A_NEXT_ELAPSE_NOT_FUTURE")
    return fire


def observe_unit_pair(
    market: Literal["KR", "US"],
    *,
    show: SystemctlShowFn,
    now: datetime,
    validate_fire: bool = True,
) -> SystemdTimerFacts:
    now_a = _require_aware(now)
    try:
        timer = dict(show(TIMER_UNITS[market]))
        service = dict(show(SERVICE_UNITS[market]))
    except ObservationWriterError:
        return SystemdTimerFacts(
            market=market,
            timer_active=False,
            service_active=False,
            next_fire_at=None,
            unit_file_state="unknown",
            observed_at=now_a,
            clarity="UNCLEAR",
        )
    except Exception:
        return SystemdTimerFacts(
            market=market,
            timer_active=False,
            service_active=False,
            next_fire_at=None,
            unit_file_state="unknown",
            observed_at=now_a,
            clarity="UNCLEAR",
        )

    unit_file_state = (timer.get("UnitFileState") or "unknown").strip() or "unknown"
    timer_active = _active((timer.get("ActiveState") or "").strip())
    service_active = _active((service.get("ActiveState") or "").strip())
    try:
        next_fire = _parse_next_elapse_usec(
            timer.get("NextElapseUSecRealtime", ""), now=now_a,
        )
        if next_fire is not None and validate_fire:
            # DST/weekend contract: must match Tue–Sat 07:00 market-local.
            next_fire = validate_next_fire(market, now_a, next_fire)
        clarity: Literal["KNOWN", "UNCLEAR"] = "KNOWN"
    except (ObservationWriterError, Md06ObservationError):
        next_fire = None
        clarity = "UNCLEAR"
        unit_file_state = "unknown" if unit_file_state == "" else unit_file_state

    if unit_file_state not in {"enabled", "disabled", "static"}:
        clarity = "UNCLEAR"

    return SystemdTimerFacts(
        market=market,
        timer_active=timer_active,
        service_active=service_active,
        next_fire_at=next_fire if clarity == "KNOWN" else None,
        unit_file_state=unit_file_state if clarity == "KNOWN" else (
            unit_file_state if unit_file_state else "unknown"
        ),
        observed_at=now_a,
        clarity=clarity,
    )


def observe_backup_guard(
    *,
    show: SystemctlShowFn,
    now: datetime,
) -> BackupGuardSnapshot:
    now_a = _require_aware(now)
    try:
        timer = dict(show(BACKUP_TIMER))
        service = dict(show(BACKUP_SERVICE))
    except ObservationWriterError:
        return BackupGuardSnapshot(
            timer_active=False,
            service_active=False,
            unit_file_state="unknown",
            observed_at=now_a,
            clarity="UNCLEAR",
        )
    except Exception:
        return BackupGuardSnapshot(
            timer_active=False,
            service_active=False,
            unit_file_state="unknown",
            observed_at=now_a,
            clarity="UNCLEAR",
        )
    unit_file_state = (timer.get("UnitFileState") or "unknown").strip() or "unknown"
    timer_active = _active((timer.get("ActiveState") or "").strip())
    service_active = _active((service.get("ActiveState") or "").strip())
    clarity: Literal["KNOWN", "UNCLEAR"] = (
        "KNOWN" if unit_file_state in {"enabled", "disabled", "static"} else "UNCLEAR"
    )
    return BackupGuardSnapshot(
        timer_active=timer_active,
        service_active=service_active,
        unit_file_state=unit_file_state,
        observed_at=now_a,
        clarity=clarity,
    )


def _apply_backup_priority(
    facts: SystemdTimerFacts,
    backup: BackupGuardSnapshot,
) -> SystemdTimerFacts:
    """When backup service is running, fail closed for MD08 HTTP windows."""
    if backup.clarity == "UNCLEAR" or backup.service_active:
        return SystemdTimerFacts(
            market=facts.market,
            timer_active=facts.timer_active,
            service_active=facts.service_active,
            next_fire_at=None,
            unit_file_state="unknown",
            observed_at=facts.observed_at,
            clarity="UNCLEAR",
        )
    return facts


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
    blocked = backup.clarity == "UNCLEAR" or backup.service_active
    if blocked:
        kr = _apply_backup_priority(kr, backup)
        us = _apply_backup_priority(us, backup)
    path = Path(kis_shared_dir) / HOST_OBSERVATION_FILENAME
    try:
        write_md06_host_observation_file(
            path, kr=kr, us=us, written_at=written_at,
        )
    except Md06ObservationError as exc:
        raise ObservationWriterError(str(exc)) from exc
    return ObservationWriteResult(
        path=path,
        written_at=written_at,
        kr=kr,
        us=us,
        backup=backup,
        backup_priority_blocked=blocked,
    )


__all__ = (
    "BACKUP_SERVICE",
    "BACKUP_TIMER",
    "POLICY_VERSION",
    "SERVICE_UNITS",
    "SHOW_PROPERTIES",
    "TIMER_UNITS",
    "BackupGuardSnapshot",
    "ObservationWriteResult",
    "ObservationWriterError",
    "SystemctlShowFn",
    "default_systemctl_show",
    "observe_backup_guard",
    "observe_unit_pair",
    "parse_systemctl_show",
    "write_observation_from_systemctl",
)
