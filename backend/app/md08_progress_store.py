"""MD08B1: durable long-history job/progress store (offline, no DB/HTTP).

Single atomic state JSON (job + all instruments). Write path:
temp → fsync → rename → parent-dir fsync. Progress advances only when the
caller supplies an explicit DbCommitProof assertion for the current window
attempt. That proof is a *caller assertion*, not a verified database commit.

Budget/token waits use resume() and do not burn the HTTP replay limit.
Real HTTP attempt replay uses resume_http_window_replay() or
recover_interrupted_running(), capped at MAX_HTTP_WINDOW_REPLAYS (3).
Conflict rollback uses ConflictFailureRef — not DbCommitProof.

MD08C1 extends each instrument with durable HTTP intent phases in the same
atomic md08-state.json. Wait pauses must keep phase NONE; real/unclear HTTP
intent forbids normal resume() bypass.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
from typing import Any, Literal, Mapping, Sequence
from uuid import UUID

from app.md08_long_history_planner import (
    DEPTH_CALENDAR_DAYS,
    CalendarWindow,
    InstrumentPlan,
    JobApprovalScope,
    PILOT_INSTRUMENTS,
    PilotApproval,
    POLICY_VERSION as PLANNER_POLICY,
    TargetDepth,
    assert_fetch_daily_window,
    inclusive_calendar_days,
    plan_contiguous_windows,
    plan_instrument,
    target_span_for_depth,
    validate_pilot_approval,
)

# C1 additive http_intent_* fields; prior V2 blobs without them fail closed.
STORE_POLICY_VERSION = "MD08C1_PROGRESS_V1"
PRIOR_REJECTED_SCHEMAS = frozenset({"MD08B1_PROGRESS_V2", "MD08B1_PROGRESS_V1"})
MAX_HTTP_WINDOW_REPLAYS = MAX_SAME_WINDOW_RESUME = 3
PEER_STOP_REASON = "MD08_PEER_INSTRUMENT_STOPPED"
# Pause reasons that are normal wait gates (no HTTP attempt burned).
WAIT_PAUSE_REASONS = frozenset({
    "MD08_BUDGET_RESERVATION_SHORTFALL",
    "MD08_USED_AT_OR_ABOVE_SPEND_CAP",
    "MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED",
    "MD08_TOKEN_NOT_READY_GAP",
    "MD08_TOKEN_NOT_READY_DENIED",
    "MD08_MD06_WINDOW_OPEN",
    "MD08_MD06_LOCK_HELD",
    "MD08_MD06_TIMER_ACTIVE",
    "MD08_MD06_SCHEDULE_UNCLEAR",
    "MD08_MD06_HEADROOM_INSUFFICIENT",
    "MD08_PAUSED",
    "MD08_EXEC_LOCK_TIMEOUT",
    "MD08_EXEC_LOCK_BUSY",
    "MD08_PREFLIGHT_SPACING",
    "MD08_PREFLIGHT_CAP",
    "MD08_PREFLIGHT_TOKEN",
    "MD08_SLICE_BUDGET_EXHAUSTED",
})
STATE_FILE = "md08-state.json"
STATE_LOCK_FILE = "md08-state.lock"
# Backward-compatible names referenced by docs/tests.
JOB_FILE = STATE_FILE
JOB_LOCK_FILE = STATE_LOCK_FILE
PROGRESS_PREFIX = "md08-progress-"  # legacy multi-file layout removed
MAX_JSON_BYTES = 65536
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_ISO_DT_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})$"
)

JobState = Literal[
    "PENDING",
    "RUNNING",
    "PAUSED",
    "FAILED",
    "CANCELLED",
    "PROCESSING_COMPLETE",
    "COVERAGE_UNVERIFIED_STOP",
]
InstrumentState = JobState
HttpIntentPhase = Literal["NONE", "INTENT_RECORDED", "REQUEST_ATTEMPTED"]
_HTTP_INTENT_PHASES = frozenset({"NONE", "INTENT_RECORDED", "REQUEST_ATTEMPTED"})
_HTTP_INTENT_ACTIVE = frozenset({"INTENT_RECORDED", "REQUEST_ATTEMPTED"})

_TERMINAL = frozenset({
    "FAILED", "CANCELLED", "PROCESSING_COMPLETE", "COVERAGE_UNVERIFIED_STOP",
})
_JOB_STATES = frozenset({
    "PENDING", "RUNNING", "PAUSED", "FAILED", "CANCELLED",
    "PROCESSING_COMPLETE", "COVERAGE_UNVERIFIED_STOP",
})
_REASON_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")


class ProgressStoreError(ValueError):
    """Fixed error code only; never OHLCV, secrets, or upstream bodies."""


@dataclass(frozen=True, slots=True)
class DbCommitProof:
    """Caller *assertion* that a DB transaction committed for this attempt.

    The store does not open a DB connection and cannot verify the commit.
    Fields bind the assertion to job identity, current window, and attempt.
    Not used for conflict rollback — see ConflictFailureRef.
    """

    job_id: str
    instrument_key: str
    window_start: date
    window_end: date
    attempt_id: str
    committed: Literal[True] = True
    is_verified_database_commit: Literal[False] = False


@dataclass(frozen=True, slots=True)
class ConflictFailureRef:
    """Identity binding for conflict rollback — NOT a DB commit assertion.

    Conflict means divergent OHLCV needs human review; the window is not
    advanced and prior bars are kept. This is a separate failure contract
    from advance_after_db_commit.
    """

    job_id: str
    instrument_key: str
    window_start: date
    window_end: date
    attempt_id: str
    is_db_commit_assertion: Literal[False] = False
    conflict_needs_review: Literal[True] = True


@dataclass(frozen=True, slots=True)
class JobRecord:
    job_id: str
    approval_id: str
    approval_scope: JobApprovalScope
    target_depth: TargetDepth
    instrument_keys: tuple[str, ...]
    state: JobState
    created_at: str
    updated_at: str
    pause_reason: str | None
    coverage_verified: Literal[False]
    history_end_proven: Literal[False]
    processing_complete: bool
    policy_version: str
    planner_policy_version: str
    fixed_approval_scope: Literal[True] = True
    allow_auto_depth_expansion: Literal[False] = False


@dataclass(frozen=True, slots=True)
class ProgressRecord:
    job_id: str
    instrument_key: str
    market: str
    symbol: str
    target_start: str
    target_end: str
    windows: tuple[tuple[str, str], ...]
    next_window_index: int
    windows_done: int
    state: InstrumentState
    same_window_resume_count: int
    current_attempt_id: str
    inserted_count: int
    unchanged_count: int
    conflict_count: int
    unverified_coverage: bool
    last_pause_reason: str | None
    coverage_verified: Literal[False]
    history_end_proven: Literal[False]
    processing_complete: bool
    updated_at: str
    policy_version: str
    # MD08C1 durable HTTP attempt intent (same atomic state file).
    http_intent_phase: HttpIntentPhase = "NONE"
    http_intent_window_index: int | None = None
    http_intent_attempt_id: str | None = None


@dataclass(frozen=True, slots=True)
class StoreState:
    job: JobRecord
    instruments: dict[str, ProgressRecord]


def instrument_key(market: str, symbol: str) -> str:
    if market not in ("KR", "US") or type(symbol) is not str or not symbol:
        raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
    if not re.fullmatch(r"[A-Z0-9.]{1,16}", symbol):
        raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
    return f"{market}:{symbol}"


def _require_exact_str(value: object, code: str = "MD08_PROGRESS_CORRUPT") -> str:
    if type(value) is not str:
        raise ProgressStoreError(code)
    return value


def _require_exact_bool(value: object, code: str = "MD08_PROGRESS_CORRUPT") -> bool:
    if type(value) is not bool:
        raise ProgressStoreError(code)
    return value


def _require_exact_int(value: object, *, min_value: int = 0,
                       code: str = "MD08_PROGRESS_CORRUPT") -> int:
    if type(value) is not int or isinstance(value, bool) or value < min_value:
        raise ProgressStoreError(code)
    return value


def _require_uuid(value: object) -> str:
    text = _require_exact_str(value)
    if _UUID_RE.fullmatch(text) is None:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    try:
        UUID(text)
    except ValueError as exc:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT") from exc
    return text


def _require_iso_date(value: object) -> str:
    text = _require_exact_str(value)
    if _ISO_DATE_RE.fullmatch(text) is None:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT") from exc
    return text


def _require_iso_dt(value: object) -> str:
    text = _require_exact_str(value)
    if _ISO_DT_RE.fullmatch(text) is None:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT") from exc
    return text


def _require_reason(value: object | None, *, allow_none: bool) -> str | None:
    if value is None:
        if allow_none:
            return None
        raise ProgressStoreError("MD08_PROGRESS_PAUSE_REASON_INVALID")
    text = _require_exact_str(value, "MD08_PROGRESS_PAUSE_REASON_INVALID")
    if _REASON_RE.fullmatch(text) is None:
        raise ProgressStoreError("MD08_PROGRESS_PAUSE_REASON_INVALID")
    return text


def _parse_date(value: str) -> date:
    if type(value) is not str or _ISO_DATE_RE.fullmatch(value) is None:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT") from exc


def _utc_now_iso(clock) -> str:
    now = clock()
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ProgressStoreError("MD08_PROGRESS_CLOCK_INVALID")
    return now.astimezone(timezone.utc).isoformat()


def _new_attempt_id() -> str:
    return str(UUID(bytes=secrets.token_bytes(16)))


def _private_dir(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() \
            or stat.S_IMODE(info.st_mode) != 0o700:
        raise ProgressStoreError("MD08_PROGRESS_DIR_UNSAFE")


def _private_file(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() \
            or stat.S_IMODE(info.st_mode) != 0o600:
        raise ProgressStoreError("MD08_PROGRESS_FILE_UNSAFE")


def _atomic_write(directory: Path, name: str, payload: Mapping[str, Any]) -> None:
    _private_dir(directory)
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True, sort_keys=True)
    if len(raw.encode("utf-8")) > MAX_JSON_BYTES:
        raise ProgressStoreError("MD08_PROGRESS_PAYLOAD_TOO_LARGE")
    temp = directory / (".md08-tmp-" + secrets.token_hex(12))
    try:
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, directory / name)
            dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except Exception:
            raise
    except ProgressStoreError:
        raise
    except Exception as exc:
        raise ProgressStoreError("MD08_PROGRESS_WRITE_FAILED") from exc
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    _private_file(directory / name)


def _read_json(path: Path) -> dict[str, Any]:
    _private_file(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ProgressStoreError("MD08_PROGRESS_READ_FAILED") from exc
    if len(raw) > MAX_JSON_BYTES:
        raise ProgressStoreError("MD08_PROGRESS_PAYLOAD_TOO_LARGE")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT") from exc
    if type(data) is not dict:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    return data


def _validate_windows(
    windows_raw: object, target_start: str, target_end: str,
) -> tuple[tuple[str, str], ...]:
    if type(windows_raw) is not list or not windows_raw:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    windows: list[tuple[str, str]] = []
    expected = _parse_date(target_start)
    end = _parse_date(target_end)
    seen: set[tuple[str, str]] = set()
    for item in windows_raw:
        if type(item) is not list or len(item) != 2:
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
        start_s = _require_iso_date(item[0])
        end_s = _require_iso_date(item[1])
        key = (start_s, end_s)
        if key in seen:
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
        seen.add(key)
        try:
            window = assert_fetch_daily_window(_parse_date(start_s), _parse_date(end_s))
        except Exception as exc:
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT") from exc
        if window.start != expected:
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
        expected = window.end + timedelta(days=1)
        windows.append(key)
    if windows[0][0] != target_start or windows[-1][1] != target_end:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if expected != end + timedelta(days=1):
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    return tuple(windows)


def _job_from_mapping(data: Mapping[str, Any]) -> JobRecord:
    required = {
        "job_id", "approval_id", "approval_scope", "target_depth",
        "instrument_keys", "state", "created_at", "updated_at", "pause_reason",
        "coverage_verified", "history_end_proven", "processing_complete",
        "policy_version", "planner_policy_version", "fixed_approval_scope",
        "allow_auto_depth_expansion",
    }
    if set(data) != required:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    keys_raw = data["instrument_keys"]
    if type(keys_raw) is not list or len(keys_raw) != 2:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    keys = tuple(_require_exact_str(k) for k in keys_raw)
    if len(set(keys)) != 2:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    state = data["state"]
    if state not in _JOB_STATES:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    scope = data["approval_scope"]
    depth = data["target_depth"]
    if scope != "PILOT_1Y_005930_AAPL" or depth != "1Y":
        raise ProgressStoreError("MD08_PROGRESS_APPROVAL_SCOPE_FIXED")
    if data["fixed_approval_scope"] is not True:
        raise ProgressStoreError("MD08_PROGRESS_APPROVAL_SCOPE_FIXED")
    if data["allow_auto_depth_expansion"] is not False:
        raise ProgressStoreError("MD08_PROGRESS_APPROVAL_SCOPE_FIXED")
    if data["coverage_verified"] is not False or data["history_end_proven"] is not False:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    policy = _require_exact_str(data["policy_version"])
    if policy != STORE_POLICY_VERSION:
        raise ProgressStoreError("MD08_PROGRESS_POLICY_MISMATCH")
    planner_policy = _require_exact_str(data["planner_policy_version"])
    if planner_policy != PLANNER_POLICY:
        raise ProgressStoreError("MD08_PROGRESS_POLICY_MISMATCH")
    processing_complete = _require_exact_bool(data["processing_complete"])
    if processing_complete is not (state == "PROCESSING_COMPLETE"):
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    pause_reason = _require_reason(
        data["pause_reason"],
        allow_none=state not in ("PAUSED", "FAILED", "CANCELLED", "COVERAGE_UNVERIFIED_STOP"),
    )
    if state in ("PENDING", "RUNNING", "PROCESSING_COMPLETE") and pause_reason is not None:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    return JobRecord(
        job_id=_require_uuid(data["job_id"]),
        approval_id=_require_exact_str(data["approval_id"]),
        approval_scope="PILOT_1Y_005930_AAPL",
        target_depth="1Y",
        instrument_keys=keys,
        state=state,  # type: ignore[arg-type]
        created_at=_require_iso_dt(data["created_at"]),
        updated_at=_require_iso_dt(data["updated_at"]),
        pause_reason=pause_reason,
        coverage_verified=False,
        history_end_proven=False,
        processing_complete=processing_complete,
        policy_version=policy,
        planner_policy_version=planner_policy,
    )


def _parse_http_intent(
    data: Mapping[str, Any], *, next_index: int, current_attempt_id: str,
) -> tuple[HttpIntentPhase, int | None, str | None]:
    phase = data["http_intent_phase"]
    if phase not in _HTTP_INTENT_PHASES:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    window_index = data["http_intent_window_index"]
    attempt_id = data["http_intent_attempt_id"]
    if phase == "NONE":
        if window_index is not None or attempt_id is not None:
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
        return "NONE", None, None
    if type(window_index) is not int or isinstance(window_index, bool) or window_index < 0:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if window_index != next_index:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    parsed_attempt = _require_uuid(attempt_id)
    if parsed_attempt != current_attempt_id:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    return phase, window_index, parsed_attempt  # type: ignore[return-value]


def _progress_from_mapping(data: Mapping[str, Any], *, job_id: str) -> ProgressRecord:
    required = {
        "job_id", "instrument_key", "market", "symbol", "target_start", "target_end",
        "windows", "next_window_index", "windows_done", "state",
        "same_window_resume_count", "current_attempt_id", "inserted_count",
        "unchanged_count", "conflict_count", "unverified_coverage",
        "last_pause_reason", "coverage_verified", "history_end_proven",
        "processing_complete", "updated_at", "policy_version",
        "http_intent_phase", "http_intent_window_index", "http_intent_attempt_id",
    }
    if set(data) != required:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if _require_uuid(data["job_id"]) != job_id:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    market = _require_exact_str(data["market"])
    symbol = _require_exact_str(data["symbol"])
    key = instrument_key(market, symbol)
    if _require_exact_str(data["instrument_key"]) != key:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    target_start = _require_iso_date(data["target_start"])
    target_end = _require_iso_date(data["target_end"])
    windows = _validate_windows(data["windows"], target_start, target_end)
    next_index = _require_exact_int(data["next_window_index"])
    windows_done = _require_exact_int(data["windows_done"])
    if next_index > len(windows) or windows_done > len(windows):
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if windows_done != next_index:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    state = data["state"]
    if state not in _JOB_STATES:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    resume_count = _require_exact_int(data["same_window_resume_count"])
    if resume_count > MAX_SAME_WINDOW_RESUME:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    inserted = _require_exact_int(data["inserted_count"])
    unchanged = _require_exact_int(data["unchanged_count"])
    conflict = _require_exact_int(data["conflict_count"])
    unverified = _require_exact_bool(data["unverified_coverage"])
    if data["coverage_verified"] is not False or data["history_end_proven"] is not False:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    processing_complete = _require_exact_bool(data["processing_complete"])
    if processing_complete is not (state == "PROCESSING_COMPLETE"):
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if processing_complete and (
        next_index != len(windows) or windows_done != len(windows) or conflict > 0
    ):
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if state == "COVERAGE_UNVERIFIED_STOP" and unverified is not True:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    policy = _require_exact_str(data["policy_version"])
    if policy != STORE_POLICY_VERSION:
        raise ProgressStoreError("MD08_PROGRESS_POLICY_MISMATCH")
    last_reason = _require_reason(
        data["last_pause_reason"],
        allow_none=state not in ("PAUSED", "FAILED", "CANCELLED", "COVERAGE_UNVERIFIED_STOP"),
    )
    current_attempt = _require_uuid(data["current_attempt_id"])
    phase, intent_window, intent_attempt = _parse_http_intent(
        data, next_index=next_index, current_attempt_id=current_attempt,
    )
    if processing_complete and phase != "NONE":
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    return ProgressRecord(
        job_id=job_id,
        instrument_key=key,
        market=market,
        symbol=symbol,
        target_start=target_start,
        target_end=target_end,
        windows=windows,
        next_window_index=next_index,
        windows_done=windows_done,
        state=state,  # type: ignore[arg-type]
        same_window_resume_count=resume_count,
        current_attempt_id=current_attempt,
        inserted_count=inserted,
        unchanged_count=unchanged,
        conflict_count=conflict,
        unverified_coverage=unverified,
        last_pause_reason=last_reason,
        coverage_verified=False,
        history_end_proven=False,
        processing_complete=processing_complete,
        updated_at=_require_iso_dt(data["updated_at"]),
        policy_version=policy,
        http_intent_phase=phase,
        http_intent_window_index=intent_window,
        http_intent_attempt_id=intent_attempt,
    )


def _state_from_dict(data: Mapping[str, Any]) -> StoreState:
    if set(data) != {"schema", "job", "instruments"}:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    schema = data["schema"]
    if schema in PRIOR_REJECTED_SCHEMAS:
        raise ProgressStoreError("MD08_PROGRESS_SCHEMA_UPGRADE_REQUIRED")
    if schema != STORE_POLICY_VERSION:
        raise ProgressStoreError("MD08_PROGRESS_POLICY_MISMATCH")
    job_raw = data["job"]
    instruments_raw = data["instruments"]
    if type(job_raw) is not dict or type(instruments_raw) is not dict:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    job = _job_from_mapping(job_raw)
    if set(instruments_raw) != set(job.instrument_keys):
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    instruments: dict[str, ProgressRecord] = {}
    for key in job.instrument_keys:
        item = instruments_raw[key]
        if type(item) is not dict:
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
        progress = _progress_from_mapping(item, job_id=job.job_id)
        if progress.instrument_key != key:
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
        instruments[key] = progress
    _revalidate_loaded_pilot_contract(job, instruments)
    _assert_cross_state_invariants(job, instruments)
    return StoreState(job=job, instruments=instruments)


def _assert_cross_state_invariants(
    job: JobRecord, instruments: Mapping[str, ProgressRecord],
) -> None:
    if job.state == "PROCESSING_COMPLETE":
        if not all(p.processing_complete for p in instruments.values()):
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if job.state in ("FAILED", "CANCELLED", "COVERAGE_UNVERIFIED_STOP"):
        # Terminal job must not leave any instrument RUNNING/PAUSED/PENDING.
        if any(p.state not in _TERMINAL for p in instruments.values()):
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
        if job.state == "FAILED" and not any(p.state == "FAILED" for p in instruments.values()):
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if job.state == "RUNNING":
        if any(p.state == "PENDING" for p in instruments.values()):
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if job.state == "PENDING":
        if any(p.state != "PENDING" for p in instruments.values()):
            raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    for progress in instruments.values():
        _assert_progress_count_invariants(progress)


def _assert_progress_count_invariants(progress: ProgressRecord) -> None:
    if progress.windows_done != progress.next_window_index:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if progress.next_window_index > len(progress.windows):
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    done_days = 0
    for idx in range(progress.windows_done):
        start_s, end_s = progress.windows[idx]
        done_days += inclusive_calendar_days(_parse_date(start_s), _parse_date(end_s))
    if progress.inserted_count + progress.unchanged_count > done_days:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if progress.same_window_resume_count > MAX_HTTP_WINDOW_REPLAYS:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")


def _revalidate_loaded_pilot_contract(
    job: JobRecord, instruments: Mapping[str, ProgressRecord],
) -> None:
    """Same create_job contract: exact pilot symbols, approval id, 365d span, windows."""
    expected_keys = tuple(sorted(f"{m}:{s}" for m, s in PILOT_INSTRUMENTS))
    if tuple(sorted(job.instrument_keys)) != expected_keys:
        raise ProgressStoreError("MD08_PROGRESS_APPROVAL_SCOPE_FIXED")
    if job.approval_scope != "PILOT_1Y_005930_AAPL" or job.target_depth != "1Y":
        raise ProgressStoreError("MD08_PROGRESS_APPROVAL_SCOPE_FIXED")
    approval = PilotApproval(
        scope="PILOT_1Y_005930_AAPL",
        approval_id=job.approval_id,
        approved_depth="1Y",
        approved_instruments=tuple(sorted(PILOT_INSTRUMENTS)),
    )
    try:
        validate_pilot_approval(approval)
    except Exception as exc:
        raise ProgressStoreError("MD08_PROGRESS_APPROVAL_SCOPE_FIXED") from exc
    for key, progress in instruments.items():
        market, symbol = key.split(":", 1)
        target_end = _parse_date(progress.target_end)
        try:
            expected = plan_instrument(
                market, symbol, target_end=target_end, depth="1Y", approval=approval,
            )
        except Exception as exc:
            raise ProgressStoreError("MD08_PROGRESS_PLAN_APPROVAL_MISMATCH") from exc
        span_days = inclusive_calendar_days(
            _parse_date(progress.target_start), _parse_date(progress.target_end),
        )
        if span_days != DEPTH_CALENDAR_DAYS["1Y"]:
            raise ProgressStoreError("MD08_PROGRESS_PLAN_APPROVAL_MISMATCH")
        expected_windows = tuple(
            (w.start.isoformat(), w.end.isoformat()) for w in expected.windows
        )
        if (
            progress.market != expected.market
            or progress.symbol != expected.symbol
            or progress.target_start != expected.target_start.isoformat()
            or progress.target_end != expected.target_end.isoformat()
            or progress.windows != expected_windows
        ):
            raise ProgressStoreError("MD08_PROGRESS_PLAN_APPROVAL_MISMATCH")


def _job_to_dict(job: JobRecord) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "approval_id": job.approval_id,
        "approval_scope": job.approval_scope,
        "target_depth": job.target_depth,
        "instrument_keys": list(job.instrument_keys),
        "state": job.state,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "pause_reason": job.pause_reason,
        "coverage_verified": False,
        "history_end_proven": False,
        "processing_complete": job.processing_complete,
        "policy_version": job.policy_version,
        "planner_policy_version": job.planner_policy_version,
        "fixed_approval_scope": True,
        "allow_auto_depth_expansion": False,
    }


def _progress_to_dict(record: ProgressRecord) -> dict[str, Any]:
    return {
        "job_id": record.job_id,
        "instrument_key": record.instrument_key,
        "market": record.market,
        "symbol": record.symbol,
        "target_start": record.target_start,
        "target_end": record.target_end,
        "windows": [list(pair) for pair in record.windows],
        "next_window_index": record.next_window_index,
        "windows_done": record.windows_done,
        "state": record.state,
        "same_window_resume_count": record.same_window_resume_count,
        "current_attempt_id": record.current_attempt_id,
        "inserted_count": record.inserted_count,
        "unchanged_count": record.unchanged_count,
        "conflict_count": record.conflict_count,
        "unverified_coverage": record.unverified_coverage,
        "last_pause_reason": record.last_pause_reason,
        "coverage_verified": False,
        "history_end_proven": False,
        "processing_complete": record.processing_complete,
        "updated_at": record.updated_at,
        "policy_version": record.policy_version,
        "http_intent_phase": record.http_intent_phase,
        "http_intent_window_index": record.http_intent_window_index,
        "http_intent_attempt_id": record.http_intent_attempt_id,
    }


def _state_to_dict(state: StoreState) -> dict[str, Any]:
    return {
        "schema": STORE_POLICY_VERSION,
        "job": _job_to_dict(state.job),
        "instruments": {
            key: _progress_to_dict(state.instruments[key])
            for key in state.job.instrument_keys
        },
    }


def _replace_job(job: JobRecord, **fields) -> JobRecord:
    values = {
        "job_id": job.job_id,
        "approval_id": job.approval_id,
        "approval_scope": job.approval_scope,
        "target_depth": job.target_depth,
        "instrument_keys": job.instrument_keys,
        "state": job.state,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "pause_reason": job.pause_reason,
        "coverage_verified": False,
        "history_end_proven": False,
        "processing_complete": job.processing_complete,
        "policy_version": job.policy_version,
        "planner_policy_version": job.planner_policy_version,
    }
    values.update(fields)
    values["coverage_verified"] = False
    values["history_end_proven"] = False
    return JobRecord(**values)  # type: ignore[arg-type]


def _clear_http_intent_fields() -> dict[str, Any]:
    return {
        "http_intent_phase": "NONE",
        "http_intent_window_index": None,
        "http_intent_attempt_id": None,
    }


def _replace_progress(progress: ProgressRecord, **fields) -> ProgressRecord:
    values = {
        "job_id": progress.job_id,
        "instrument_key": progress.instrument_key,
        "market": progress.market,
        "symbol": progress.symbol,
        "target_start": progress.target_start,
        "target_end": progress.target_end,
        "windows": progress.windows,
        "next_window_index": progress.next_window_index,
        "windows_done": progress.windows_done,
        "state": progress.state,
        "same_window_resume_count": progress.same_window_resume_count,
        "current_attempt_id": progress.current_attempt_id,
        "inserted_count": progress.inserted_count,
        "unchanged_count": progress.unchanged_count,
        "conflict_count": progress.conflict_count,
        "unverified_coverage": progress.unverified_coverage,
        "last_pause_reason": progress.last_pause_reason,
        "coverage_verified": False,
        "history_end_proven": False,
        "processing_complete": progress.processing_complete,
        "updated_at": progress.updated_at,
        "policy_version": progress.policy_version,
        "http_intent_phase": progress.http_intent_phase,
        "http_intent_window_index": progress.http_intent_window_index,
        "http_intent_attempt_id": progress.http_intent_attempt_id,
    }
    values.update(fields)
    values["coverage_verified"] = False
    values["history_end_proven"] = False
    return ProgressRecord(**values)  # type: ignore[arg-type]


def _revalidate_plan_against_approval(
    plan: InstrumentPlan, approval: PilotApproval,
) -> None:
    """Reject arbitrary plans that bypass the fixed 1Y pilot span/instruments."""
    validate_pilot_approval(approval)
    if not isinstance(plan, InstrumentPlan):
        raise ProgressStoreError("MD08_PROGRESS_PLAN_INVALID")
    if plan.coverage_verified is not False or plan.history_end_proven is not False:
        raise ProgressStoreError("MD08_PROGRESS_PLAN_INVALID")
    if plan.kr_calendar_days_are_not_trading_bar_counts is not True:
        raise ProgressStoreError("MD08_PROGRESS_PLAN_INVALID")
    expected = plan_instrument(
        plan.market, plan.symbol,
        target_end=plan.target_end, depth="1Y", approval=approval,
    )
    if (
        plan.market != expected.market
        or plan.symbol != expected.symbol
        or plan.target_depth != "1Y"
        or plan.target_start != expected.target_start
        or plan.target_end != expected.target_end
        or plan.windows != expected.windows
        or plan.planning_window_estimate != expected.planning_window_estimate
    ):
        raise ProgressStoreError("MD08_PROGRESS_PLAN_APPROVAL_MISMATCH")
    # Also reject span tampering via alternate constructors.
    start, end = target_span_for_depth("1Y", plan.target_end)
    if plan.target_start != start or plan.target_end != end:
        raise ProgressStoreError("MD08_PROGRESS_PLAN_APPROVAL_MISMATCH")
    if plan.windows != plan_contiguous_windows(start, end):
        raise ProgressStoreError("MD08_PROGRESS_PLAN_APPROVAL_MISMATCH")


def _require_nonterminal_job(job: JobRecord) -> None:
    if job.state in _TERMINAL:
        raise ProgressStoreError("MD08_PROGRESS_TERMINAL_MUTATION_BLOCKED")


def _require_counts(*, inserted: int, unchanged: int) -> None:
    for value in (inserted, unchanged):
        if type(value) is not int or isinstance(value, bool) or value < 0:
            raise ProgressStoreError("MD08_PROGRESS_COUNT_INVALID")


def _stop_peer_instruments(
    instruments: Mapping[str, ProgressRecord],
    *,
    keep_key: str,
    now: str,
    reason: str = PEER_STOP_REASON,
) -> dict[str, ProgressRecord]:
    """Terminal job stop: cancel non-complete peers; preserve COMPLETE/terminal."""
    out: dict[str, ProgressRecord] = {}
    for key, progress in instruments.items():
        if key == keep_key:
            out[key] = progress
            continue
        if progress.state in _TERMINAL or progress.processing_complete:
            out[key] = progress
            continue
        out[key] = _replace_progress(
            progress,
            state="CANCELLED",
            updated_at=now,
            last_pause_reason=reason,
            processing_complete=False,
        )
    return out


def _burn_http_window_replay(
    progress: ProgressRecord, *, now: str, reason: str | None,
) -> ProgressRecord:
    if progress.same_window_resume_count >= MAX_HTTP_WINDOW_REPLAYS:
        raise ProgressStoreError("MD08_PROGRESS_RESUME_LIMIT")
    return _replace_progress(
        progress,
        state="RUNNING",
        same_window_resume_count=progress.same_window_resume_count + 1,
        current_attempt_id=_new_attempt_id(),
        last_pause_reason=reason,
        updated_at=now,
        **_clear_http_intent_fields(),
    )


def _wait_resume_progress(progress: ProgressRecord, *, now: str) -> ProgressRecord:
    """PAUSED → RUNNING without burning HTTP replay (wait/budget/token gates)."""
    return _replace_progress(
        progress,
        state="RUNNING",
        current_attempt_id=_new_attempt_id(),
        last_pause_reason=None,
        updated_at=now,
        **_clear_http_intent_fields(),
    )


class Md08ProgressStore:
    """Private directory with one atomic md08-state.json + exclusive flock."""

    def __init__(self, directory: Path, *, clock=None):
        self._dir = Path(directory)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if not self._dir.exists():
            self._dir.mkdir(mode=0o700)
        _private_dir(self._dir)
        self._held_lock_fd: int | None = None
        self._held_lock_owner: int | None = None
        # Process-local: intents recorded under this process's hold_lock that may
        # still be aborted pre-debit. Crash clears memory → abort forbidden.
        self._abortable_intents: set[tuple[str, str]] = set()

    def _require_held_lock_owner(self) -> None:
        owner = self._held_lock_owner
        if self._held_lock_fd is None or owner is None:
            raise ProgressStoreError("MD08_PROGRESS_LOCK_OWNER_MISMATCH")
        if threading.get_ident() != owner:
            raise ProgressStoreError("MD08_PROGRESS_LOCK_OWNER_MISMATCH")

    def _lock_fd(self):
        path = self._dir / STATE_LOCK_FILE
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            _private_file(path)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise ProgressStoreError("MD08_PROGRESS_LOCK_BUSY") from None
        except Exception:
            os.close(fd)
            raise
        return fd

    def _with_lock(self, fn):
        if self._held_lock_fd is not None:
            self._require_held_lock_owner()
            return fn()
        fd = self._lock_fd()
        try:
            return fn()
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    @contextmanager
    def hold_lock(self):
        """Hold progress flock across nested ops (md06 → md08 → kis order).

        Thread-owned: only the acquiring thread may use nested `_with_lock`.
        Prevents taking md08 lock while already under KIS flock (deadlock).
        Caller must already hold MD06 collector lock before this.
        """
        if self._held_lock_fd is not None:
            raise ProgressStoreError("MD08_PROGRESS_LOCK_REENTRY")
        fd = self._lock_fd()
        self._held_lock_fd = fd
        self._held_lock_owner = threading.get_ident()
        self._abortable_intents.clear()
        try:
            yield
        finally:
            self._abortable_intents.clear()
            self._held_lock_owner = None
            self._held_lock_fd = None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _load(self) -> StoreState:
        path = self._dir / STATE_FILE
        if not path.exists():
            raise ProgressStoreError("MD08_PROGRESS_JOB_MISSING")
        return _state_from_dict(_read_json(path))

    def _save(self, state: StoreState) -> None:
        _assert_cross_state_invariants(state.job, state.instruments)
        # Round-trip validate before durable write (fail closed).
        _state_from_dict(_state_to_dict(state))
        _atomic_write(self._dir, STATE_FILE, _state_to_dict(state))

    def create_job(
        self,
        *,
        approval: PilotApproval,
        plans: Sequence[InstrumentPlan],
        job_id: str | None = None,
    ) -> JobRecord:
        validate_pilot_approval(approval)
        if type(plans) not in (tuple, list) or len(plans) != 2:
            raise ProgressStoreError("MD08_PROGRESS_PILOT_REQUIRES_TWO_PLANS")
        for plan in plans:
            _revalidate_plan_against_approval(plan, approval)
        keys = tuple(sorted(instrument_key(p.market, p.symbol) for p in plans))
        expected = tuple(sorted(
            instrument_key(m, s) for m, s in approval.approved_instruments
        ))
        if keys != expected:
            raise ProgressStoreError("MD08_PROGRESS_PLAN_APPROVAL_MISMATCH")
        if job_id is not None:
            job_id = _require_uuid(job_id)

        def body():
            if (self._dir / STATE_FILE).exists():
                raise ProgressStoreError("MD08_PROGRESS_JOB_EXISTS")
            now = _utc_now_iso(self._clock)
            jid = job_id or _new_attempt_id()
            instruments: dict[str, ProgressRecord] = {}
            ordered_keys: list[str] = []
            for plan in plans:
                key = instrument_key(plan.market, plan.symbol)
                ordered_keys.append(key)
                windows = tuple(
                    (w.start.isoformat(), w.end.isoformat()) for w in plan.windows
                )
                instruments[key] = ProgressRecord(
                    job_id=jid,
                    instrument_key=key,
                    market=plan.market,
                    symbol=plan.symbol,
                    target_start=plan.target_start.isoformat(),
                    target_end=plan.target_end.isoformat(),
                    windows=windows,
                    next_window_index=0,
                    windows_done=0,
                    state="PENDING",
                    same_window_resume_count=0,
                    current_attempt_id=_new_attempt_id(),
                    inserted_count=0,
                    unchanged_count=0,
                    conflict_count=0,
                    unverified_coverage=False,
                    last_pause_reason=None,
                    coverage_verified=False,
                    history_end_proven=False,
                    processing_complete=False,
                    updated_at=now,
                    policy_version=STORE_POLICY_VERSION,
                    http_intent_phase="NONE",
                    http_intent_window_index=None,
                    http_intent_attempt_id=None,
                )
            job = JobRecord(
                job_id=jid,
                approval_id=approval.approval_id,
                approval_scope=approval.scope,
                target_depth="1Y",
                instrument_keys=tuple(ordered_keys),
                state="PENDING",
                created_at=now,
                updated_at=now,
                pause_reason=None,
                coverage_verified=False,
                history_end_proven=False,
                processing_complete=False,
                policy_version=STORE_POLICY_VERSION,
                planner_policy_version=PLANNER_POLICY,
            )
            self._save(StoreState(job=job, instruments=instruments))
            return job

        return self._with_lock(body)

    def load_job(self) -> JobRecord:
        return self._with_lock(lambda: self._load().job)

    def load_progress(self, key: str) -> ProgressRecord:
        def body():
            state = self._load()
            if key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            return state.instruments[key]
        return self._with_lock(body)

    def load_state(self) -> StoreState:
        return self._with_lock(self._load)

    def current_window(self, key: str) -> CalendarWindow | None:
        progress = self.load_progress(key)
        if progress.next_window_index >= len(progress.windows):
            return None
        start_s, end_s = progress.windows[progress.next_window_index]
        return CalendarWindow(_parse_date(start_s), _parse_date(end_s))

    def current_attempt_id(self, key: str) -> str:
        return self.load_progress(key).current_attempt_id

    def start(self) -> JobRecord:
        """PENDING → RUNNING. First start only; does not increment resume count."""
        def body():
            state = self._load()
            job = state.job
            if job.state != "PENDING":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            now = _utc_now_iso(self._clock)
            instruments = {
                key: _replace_progress(
                    progress, state="RUNNING", updated_at=now, last_pause_reason=None,
                )
                for key, progress in state.instruments.items()
            }
            new_job = _replace_job(
                job, state="RUNNING", updated_at=now, pause_reason=None,
                processing_complete=False,
            )
            self._save(StoreState(job=new_job, instruments=instruments))
            return new_job
        return self._with_lock(body)

    def transition_job(self, new_state: JobState, *, reason: str | None = None) -> JobRecord:
        """Limited transitions. RUNNING may not be entered here (use start/resume/recover)."""
        if new_state == "RUNNING":
            raise ProgressStoreError("MD08_PROGRESS_RESUME_BYPASS_FORBIDDEN")
        if new_state == "PAUSED":
            return self.pause(reason=_require_reason(reason, allow_none=False) or "MD08_PAUSED")
        if new_state == "CANCELLED":
            return self.cancel(reason=_require_reason(reason, allow_none=False) or "MD08_CANCELLED_BY_OWNER")
        if new_state == "FAILED":
            raise ProgressStoreError("MD08_PROGRESS_USE_FAIL_INSTRUMENT")
        if new_state == "COVERAGE_UNVERIFIED_STOP":
            raise ProgressStoreError("MD08_PROGRESS_USE_COVERAGE_STOP")
        if new_state == "PROCESSING_COMPLETE":
            raise ProgressStoreError("MD08_PROGRESS_USE_COMMIT_ADVANCE")
        raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")

    def pause(self, *, reason: str) -> JobRecord:
        reason = _require_reason(reason, allow_none=False)  # type: ignore[assignment]

        def body():
            state = self._load()
            job = state.job
            _require_nonterminal_job(job)
            if job.state not in ("PENDING", "RUNNING"):
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            now = _utc_now_iso(self._clock)
            instruments = {}
            for key, progress in state.instruments.items():
                if progress.state in _TERMINAL or progress.processing_complete:
                    instruments[key] = progress
                    continue
                instruments[key] = _replace_progress(
                    progress, state="PAUSED", updated_at=now, last_pause_reason=reason,
                )
            new_job = _replace_job(
                job, state="PAUSED", updated_at=now, pause_reason=reason,
                processing_complete=False,
            )
            self._save(StoreState(job=new_job, instruments=instruments))
            return new_job
        return self._with_lock(body)

    def resume(self) -> JobRecord:
        """PAUSED → RUNNING after wait/budget/token pause.

        Does **not** burn the HTTP window replay limit. Rotates attempt ids so
        stale commit proofs cannot advance. Real HTTP replays must use
        resume_http_window_replay() or recover_interrupted_running().
        Forbidden when any non-terminal instrument has durable HTTP intent.
        """
        def body():
            state = self._load()
            job = state.job
            if job.state != "PAUSED":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            for progress in state.instruments.values():
                if progress.state in _TERMINAL or progress.processing_complete:
                    continue
                if progress.http_intent_phase in _HTTP_INTENT_ACTIVE:
                    raise ProgressStoreError("MD08_PROGRESS_RESUME_BYPASS_FORBIDDEN")
            now = _utc_now_iso(self._clock)
            instruments = {}
            for key, progress in state.instruments.items():
                if progress.state in _TERMINAL or progress.processing_complete:
                    instruments[key] = progress
                    continue
                if progress.state != "PAUSED":
                    raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
                instruments[key] = _wait_resume_progress(progress, now=now)
            new_job = _replace_job(
                job, state="RUNNING", updated_at=now, pause_reason=None,
                processing_complete=False,
            )
            self._save(StoreState(job=new_job, instruments=instruments))
            return new_job
        return self._with_lock(body)

    def resume_http_window_replay(self, key: str | None = None) -> JobRecord:
        """PAUSED → RUNNING after a real/unclear HTTP attempt that must replay.

        Burns toward MAX_HTTP_WINDOW_REPLAYS (3) **only** for instruments that
        still have durable HTTP intent. Peers without intent wait-resume with
        no replay charge. Active peer intents are never silently wiped.

        key=None: burn every paused instrument that has active intent (no
        legacy burn-all bypass when intent is absent).
        key=str: that instrument must have active intent; peers follow the
        same intent-only burn rule.
        """
        if key is not None:
            if ":" not in key:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            market, symbol = key.split(":", 1)
            if instrument_key(market, symbol) != key:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")

        def body():
            state = self._load()
            job = state.job
            if job.state != "PAUSED":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            if key is not None and key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            if key is not None:
                target = state.instruments[key]
                if target.state not in _TERMINAL and not target.processing_complete:
                    if target.http_intent_phase not in _HTTP_INTENT_ACTIVE:
                        raise ProgressStoreError("MD08_PROGRESS_HTTP_INTENT_REQUIRED")
            active_intent_keys = {
                item_key for item_key, progress in state.instruments.items()
                if progress.state not in _TERMINAL
                and not progress.processing_complete
                and progress.http_intent_phase in _HTTP_INTENT_ACTIVE
            }
            if key is None and not active_intent_keys:
                raise ProgressStoreError("MD08_PROGRESS_HTTP_INTENT_REQUIRED")
            now = _utc_now_iso(self._clock)
            instruments = {}
            for item_key, progress in state.instruments.items():
                if progress.state in _TERMINAL or progress.processing_complete:
                    instruments[item_key] = progress
                    continue
                if progress.state != "PAUSED":
                    raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
                if progress.http_intent_phase in _HTTP_INTENT_ACTIVE:
                    instruments[item_key] = _burn_http_window_replay(
                        progress, now=now, reason=None,
                    )
                else:
                    instruments[item_key] = _wait_resume_progress(progress, now=now)
            new_job = _replace_job(
                job, state="RUNNING", updated_at=now, pause_reason=None,
                processing_complete=False,
            )
            self._save(StoreState(job=new_job, instruments=instruments))
            return new_job
        return self._with_lock(body)

    def recover_interrupted_running(
        self, key: str | None = None, *, reason: str = "MD08_CRASH_RECOVERY",
    ) -> JobRecord:
        """Explicit recovery when durable state is RUNNING after a crash.

        Burns replay **only** for instruments with durable HTTP intent (unclear
        whether HTTP completed). Stale RUNNING + intent NONE rotates attempt id
        with **no** replay charge. Peer active intents are never silently cleared.
        ``key`` selects which instrument must exist; burn still follows intent.
        """
        reason = _require_reason(reason, allow_none=False)  # type: ignore[assignment]
        if key is not None and ":" not in key:
            raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")

        def body():
            state = self._load()
            job = state.job
            if job.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            if key is not None and key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            now = _utc_now_iso(self._clock)
            instruments = {}
            for item_key, progress in state.instruments.items():
                if progress.state in _TERMINAL or progress.processing_complete:
                    instruments[item_key] = progress
                    continue
                if progress.state != "RUNNING":
                    raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
                if progress.http_intent_phase in _HTTP_INTENT_ACTIVE:
                    instruments[item_key] = _burn_http_window_replay(
                        progress, now=now, reason=reason,
                    )
                else:
                    # No intent: rotate attempt id only; do not invent a burn.
                    instruments[item_key] = _replace_progress(
                        progress,
                        current_attempt_id=_new_attempt_id(),
                        updated_at=now,
                        **_clear_http_intent_fields(),
                    )
            new_job = _replace_job(
                job, state="RUNNING", updated_at=now, pause_reason=None,
                processing_complete=False,
            )
            self._save(StoreState(job=new_job, instruments=instruments))
            # Crash recovery never inherits prior abort allowances.
            self._abortable_intents.clear()
            return new_job
        return self._with_lock(body)

    def cancel(self, *, reason: str = "MD08_CANCELLED_BY_OWNER") -> JobRecord:
        reason = _require_reason(reason, allow_none=False)  # type: ignore[assignment]

        def body():
            state = self._load()
            job = state.job
            _require_nonterminal_job(job)
            now = _utc_now_iso(self._clock)
            instruments = {}
            for key, progress in state.instruments.items():
                if progress.state in _TERMINAL:
                    instruments[key] = progress
                    continue
                instruments[key] = _replace_progress(
                    progress, state="CANCELLED", updated_at=now, last_pause_reason=reason,
                    processing_complete=False,
                )
            new_job = _replace_job(
                job, state="CANCELLED", updated_at=now, pause_reason=reason,
                processing_complete=False,
            )
            self._save(StoreState(job=new_job, instruments=instruments))
            return new_job
        return self._with_lock(body)

    def mark_unverified_coverage_stop(self, key: str, *, reason: str) -> ProgressRecord:
        reason = _require_reason(reason, allow_none=False)  # type: ignore[assignment]

        def body():
            state = self._load()
            job = state.job
            _require_nonterminal_job(job)
            if job.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            if key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            progress = state.instruments[key]
            if progress.state in _TERMINAL:
                raise ProgressStoreError("MD08_PROGRESS_TERMINAL_MUTATION_BLOCKED")
            if progress.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            now = _utc_now_iso(self._clock)
            updated = _replace_progress(
                progress,
                state="COVERAGE_UNVERIFIED_STOP",
                unverified_coverage=True,
                last_pause_reason=reason,
                processing_complete=False,
                updated_at=now,
            )
            instruments = _stop_peer_instruments(
                state.instruments, keep_key=key, now=now,
            )
            instruments[key] = updated
            new_job = _replace_job(
                job, state="COVERAGE_UNVERIFIED_STOP", updated_at=now, pause_reason=reason,
                processing_complete=False,
            )
            self._save(StoreState(job=new_job, instruments=instruments))
            return updated
        return self._with_lock(body)

    def fail_instrument(self, key: str, *, reason: str) -> ProgressRecord:
        reason = _require_reason(reason, allow_none=False)  # type: ignore[assignment]

        def body():
            state = self._load()
            job = state.job
            _require_nonterminal_job(job)
            if key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            progress = state.instruments[key]
            if progress.state in _TERMINAL:
                raise ProgressStoreError("MD08_PROGRESS_TERMINAL_MUTATION_BLOCKED")
            now = _utc_now_iso(self._clock)
            updated = _replace_progress(
                progress,
                state="FAILED",
                last_pause_reason=reason,
                processing_complete=False,
                updated_at=now,
            )
            instruments = _stop_peer_instruments(
                state.instruments, keep_key=key, now=now,
            )
            instruments[key] = updated
            new_job = _replace_job(
                job, state="FAILED", updated_at=now, pause_reason=reason,
                processing_complete=False,
            )
            self._save(StoreState(job=new_job, instruments=instruments))
            return updated
        return self._with_lock(body)

    def mark_conflict_failure(self, key: str, ref: ConflictFailureRef) -> ProgressRecord:
        """Conflict rollback failure — NOT a DB commit assertion path.

        Does not advance the window cursor. Stops peer non-complete instruments
        while preserving already COMPLETE peers.
        """
        if not isinstance(ref, ConflictFailureRef):
            raise ProgressStoreError("MD08_PROGRESS_CONFLICT_REF_REQUIRED")
        if ref.is_db_commit_assertion is not False or ref.conflict_needs_review is not True:
            raise ProgressStoreError("MD08_PROGRESS_CONFLICT_REF_REQUIRED")
        if isinstance(ref, DbCommitProof):  # pragma: no cover - mutually exclusive types
            raise ProgressStoreError("MD08_PROGRESS_CONFLICT_REF_REQUIRED")

        def body():
            state = self._load()
            job = state.job
            _require_nonterminal_job(job)
            if job.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_COMMIT_REQUIRES_RUNNING")
            if key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            progress = state.instruments[key]
            if progress.state in _TERMINAL:
                raise ProgressStoreError("MD08_PROGRESS_TERMINAL_MUTATION_BLOCKED")
            if progress.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_COMMIT_REQUIRES_RUNNING")
            if ref.job_id != job.job_id or ref.instrument_key != key:
                raise ProgressStoreError("MD08_PROGRESS_CONFLICT_REF_MISMATCH")
            if ref.attempt_id != progress.current_attempt_id:
                raise ProgressStoreError("MD08_PROGRESS_CONFLICT_REF_MISMATCH")
            if progress.next_window_index >= len(progress.windows):
                raise ProgressStoreError("MD08_PROGRESS_NO_CURRENT_WINDOW")
            start_s, end_s = progress.windows[progress.next_window_index]
            if ref.window_start != _parse_date(start_s) \
                    or ref.window_end != _parse_date(end_s):
                raise ProgressStoreError("MD08_PROGRESS_CONFLICT_REF_MISMATCH")

            now = _utc_now_iso(self._clock)
            updated = _replace_progress(
                progress,
                state="FAILED",
                conflict_count=progress.conflict_count + 1,
                last_pause_reason="MD08_PRICE_BAR_CONFLICT_NEEDS_REVIEW",
                processing_complete=False,
                updated_at=now,
            )
            instruments = _stop_peer_instruments(
                state.instruments, keep_key=key, now=now,
            )
            instruments[key] = updated
            new_job = _replace_job(
                job, state="FAILED", updated_at=now,
                pause_reason="MD08_PRICE_BAR_CONFLICT_NEEDS_REVIEW",
                processing_complete=False,
            )
            self._save(StoreState(job=new_job, instruments=instruments))
            return updated
        return self._with_lock(body)

    def advance_after_db_commit(
        self,
        key: str,
        proof: DbCommitProof,
        *,
        inserted: int = 0,
        unchanged: int = 0,
        conflict: int = 0,
        unverified_coverage: bool = False,
    ) -> ProgressRecord:
        """Advance only while job+instrument are RUNNING, after caller commit assertion."""
        if conflict != 0:
            raise ProgressStoreError("MD08_PROGRESS_USE_CONFLICT_FAILURE")
        if not isinstance(proof, DbCommitProof):
            raise ProgressStoreError("MD08_PROGRESS_COMMIT_PROOF_REQUIRED")
        if isinstance(proof, ConflictFailureRef):  # pragma: no cover
            raise ProgressStoreError("MD08_PROGRESS_COMMIT_PROOF_REQUIRED")
        if proof.committed is not True or proof.is_verified_database_commit is not False:
            raise ProgressStoreError("MD08_PROGRESS_COMMIT_PROOF_REQUIRED")
        if type(unverified_coverage) is not bool:
            raise ProgressStoreError("MD08_PROGRESS_COUNT_INVALID")
        _require_counts(inserted=inserted, unchanged=unchanged)

        def body():
            state = self._load()
            job = state.job
            _require_nonterminal_job(job)
            if job.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_COMMIT_REQUIRES_RUNNING")
            if key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            progress = state.instruments[key]
            if progress.state in _TERMINAL:
                raise ProgressStoreError("MD08_PROGRESS_TERMINAL_MUTATION_BLOCKED")
            if progress.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_COMMIT_REQUIRES_RUNNING")
            if proof.job_id != job.job_id or proof.instrument_key != key:
                raise ProgressStoreError("MD08_PROGRESS_COMMIT_PROOF_MISMATCH")
            if proof.attempt_id != progress.current_attempt_id:
                raise ProgressStoreError("MD08_PROGRESS_COMMIT_PROOF_MISMATCH")
            if progress.next_window_index >= len(progress.windows):
                raise ProgressStoreError("MD08_PROGRESS_NO_CURRENT_WINDOW")
            start_s, end_s = progress.windows[progress.next_window_index]
            window_start = _parse_date(start_s)
            window_end = _parse_date(end_s)
            if proof.window_start != window_start or proof.window_end != window_end:
                raise ProgressStoreError("MD08_PROGRESS_COMMIT_PROOF_MISMATCH")
            window_days = inclusive_calendar_days(window_start, window_end)
            if inserted + unchanged > window_days:
                raise ProgressStoreError("MD08_PROGRESS_WINDOW_COUNT_EXCEEDS_DAYS")
            next_inserted = progress.inserted_count + inserted
            next_unchanged = progress.unchanged_count + unchanged
            # Inclusive days of windows that will be done after this advance.
            done_days = window_days
            for idx in range(progress.windows_done):
                prior_s, prior_e = progress.windows[idx]
                done_days += inclusive_calendar_days(
                    _parse_date(prior_s), _parse_date(prior_e),
                )
            if next_inserted + next_unchanged > done_days:
                raise ProgressStoreError("MD08_PROGRESS_CUMULATIVE_COUNT_EXCEEDS_DAYS")

            now = _utc_now_iso(self._clock)
            instruments = dict(state.instruments)
            next_index = progress.next_window_index + 1
            done = progress.windows_done + 1
            complete = next_index >= len(progress.windows)
            updated = _replace_progress(
                progress,
                next_window_index=next_index,
                windows_done=done,
                state="PROCESSING_COMPLETE" if complete else "RUNNING",
                same_window_resume_count=0,
                current_attempt_id=_new_attempt_id() if not complete else progress.current_attempt_id,
                inserted_count=next_inserted,
                unchanged_count=next_unchanged,
                unverified_coverage=progress.unverified_coverage or unverified_coverage,
                last_pause_reason=None,
                processing_complete=complete,
                updated_at=now,
                **_clear_http_intent_fields(),
            )
            instruments[key] = updated
            all_done = all(p.processing_complete for p in instruments.values())
            if all_done:
                new_job = _replace_job(
                    job, state="PROCESSING_COMPLETE", updated_at=now, pause_reason=None,
                    processing_complete=True,
                )
            else:
                new_job = _replace_job(job, updated_at=now)
            self._save(StoreState(job=new_job, instruments=instruments))
            return updated
        return self._with_lock(body)

    def record_http_intent(self, key: str) -> ProgressRecord:
        """Durable INTENT_RECORDED before outbound HTTP. Fail closed if cancelled.

        When recorded under a held progress lock, the (key, attempt_id) is marked
        abortable for this process only until debit/HTTP begins or hold_lock ends.
        """
        if ":" not in key:
            raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")

        def body():
            state = self._load()
            job = state.job
            _require_nonterminal_job(job)
            if job.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            if key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            progress = state.instruments[key]
            if progress.state in _TERMINAL:
                raise ProgressStoreError("MD08_PROGRESS_TERMINAL_MUTATION_BLOCKED")
            if progress.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            if progress.next_window_index >= len(progress.windows):
                raise ProgressStoreError("MD08_PROGRESS_NO_CURRENT_WINDOW")
            if progress.http_intent_phase != "NONE":
                raise ProgressStoreError("MD08_PROGRESS_HTTP_INTENT_ACTIVE")
            now = _utc_now_iso(self._clock)
            updated = _replace_progress(
                progress,
                http_intent_phase="INTENT_RECORDED",
                http_intent_window_index=progress.next_window_index,
                http_intent_attempt_id=progress.current_attempt_id,
                updated_at=now,
            )
            instruments = dict(state.instruments)
            instruments[key] = updated
            self._save(StoreState(job=_replace_job(job, updated_at=now), instruments=instruments))
            if self._held_lock_fd is not None:
                self._abortable_intents.add((key, progress.current_attempt_id))
            return updated
        return self._with_lock(body)

    def mark_http_request_attempted(self, key: str) -> ProgressRecord:
        """INTENT_RECORDED → REQUEST_ATTEMPTED after a real HTTP attempt began/finished."""
        if ":" not in key:
            raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")

        def body():
            state = self._load()
            job = state.job
            _require_nonterminal_job(job)
            if job.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            if key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            progress = state.instruments[key]
            if progress.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            if progress.http_intent_phase != "INTENT_RECORDED":
                raise ProgressStoreError("MD08_PROGRESS_HTTP_INTENT_REQUIRED")
            if (
                progress.http_intent_window_index != progress.next_window_index
                or progress.http_intent_attempt_id != progress.current_attempt_id
            ):
                raise ProgressStoreError("MD08_PROGRESS_HTTP_INTENT_MISMATCH")
            now = _utc_now_iso(self._clock)
            updated = _replace_progress(
                progress,
                http_intent_phase="REQUEST_ATTEMPTED",
                updated_at=now,
            )
            instruments = dict(state.instruments)
            instruments[key] = updated
            self._save(StoreState(job=_replace_job(job, updated_at=now), instruments=instruments))
            # Debit/HTTP began — abort no longer allowed for this intent.
            self._abortable_intents.discard((key, progress.current_attempt_id))
            return updated
        return self._with_lock(body)

    def clear_http_intent(self, key: str) -> ProgressRecord:
        """Forbidden for INTENT_RECORDED/REQUEST_ATTEMPTED (unclear/real HTTP).

        Use abort_intent_before_http() only when the same attempt is proven to
        have had no debit/HTTP yet (in-lock gate rejection before reserve).
        """
        if ":" not in key:
            raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")

        def body():
            state = self._load()
            job = state.job
            _require_nonterminal_job(job)
            if key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            progress = state.instruments[key]
            if progress.state in _TERMINAL:
                raise ProgressStoreError("MD08_PROGRESS_TERMINAL_MUTATION_BLOCKED")
            if progress.http_intent_phase in _HTTP_INTENT_ACTIVE:
                raise ProgressStoreError("MD08_PROGRESS_HTTP_INTENT_CLEAR_FORBIDDEN")
            return progress
        return self._with_lock(body)

    def abort_intent_before_http(self, key: str, *, attempt_id: str) -> ProgressRecord:
        """Clear INTENT_RECORDED only for this process's pre-debit invocation intent.

        Requires ``(key, attempt_id)`` in the process-local abort allowance set when
        ``record_http_intent`` ran under the current ``hold_lock``. Crash leftovers
        (no allowance) and REQUEST_ATTEMPTED intents cannot be cleared here.
        """
        if ":" not in key:
            raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
        attempt_id = _require_uuid(attempt_id)

        def body():
            state = self._load()
            job = state.job
            _require_nonterminal_job(job)
            if job.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            if key not in state.instruments:
                raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
            progress = state.instruments[key]
            if progress.state != "RUNNING":
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            if progress.http_intent_phase != "INTENT_RECORDED":
                raise ProgressStoreError("MD08_PROGRESS_HTTP_INTENT_REQUIRED")
            if (
                progress.http_intent_attempt_id != attempt_id
                or progress.current_attempt_id != attempt_id
            ):
                raise ProgressStoreError("MD08_PROGRESS_HTTP_INTENT_MISMATCH")
            if (key, attempt_id) not in self._abortable_intents:
                # Crash / foreign intent — must recover/replay, never delete.
                raise ProgressStoreError("MD08_PROGRESS_HTTP_INTENT_ABORT_FORBIDDEN")
            now = _utc_now_iso(self._clock)
            updated = _replace_progress(progress, updated_at=now, **_clear_http_intent_fields())
            instruments = dict(state.instruments)
            instruments[key] = updated
            self._save(StoreState(job=_replace_job(job, updated_at=now), instruments=instruments))
            self._abortable_intents.discard((key, attempt_id))
            return updated
        return self._with_lock(body)


def _readonly_open_flags() -> int:
    flags = os.O_RDONLY | os.O_NOFOLLOW
    # Avoid blocking forever on FIFO/device nodes before fstat rejects them.
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    return flags


def _open_private_readonly_file(path: Path) -> tuple[int, os.stat_result]:
    """Open an existing regular 0600 file without following symlinks.

    Uses the opened FD's ``fstat`` (not a second path lookup) for type/owner/
    mode/size checks. Does not create files. Writer contracts unchanged.
    """
    try:
        fd = os.open(path, _readonly_open_flags())
    except FileNotFoundError:
        raise
    except OSError as exc:
        err = getattr(exc, "errno", None)
        if err in {errno.ELOOP, getattr(errno, "EOPNOTSUPP", -1)}:
            raise ProgressStoreError("MD08_PROGRESS_FILE_UNSAFE") from exc
        if err in {errno.EACCES, errno.EPERM}:
            raise ProgressStoreError("MD08_PROGRESS_FILE_UNSAFE") from exc
        raise ProgressStoreError("MD08_PROGRESS_READ_FAILED") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ProgressStoreError("MD08_PROGRESS_FILE_UNSAFE")
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ProgressStoreError("MD08_PROGRESS_FILE_UNSAFE")
        if info.st_size < 0 or info.st_size > MAX_JSON_BYTES:
            raise ProgressStoreError("MD08_PROGRESS_PAYLOAD_TOO_LARGE")
        return fd, info
    except ProgressStoreError:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        raise ProgressStoreError("MD08_PROGRESS_READ_FAILED") from exc


def _read_json_from_fd(fd: int, *, size_hint: int) -> dict[str, Any]:
    chunks: list[bytes] = []
    remaining = max(int(size_hint), 0) + 1
    total = 0
    while remaining > 0:
        try:
            block = os.read(fd, min(65536, remaining))
        except BlockingIOError as exc:
            raise ProgressStoreError("MD08_PROGRESS_READ_FAILED") from exc
        except OSError as exc:
            raise ProgressStoreError("MD08_PROGRESS_READ_FAILED") from exc
        if not block:
            break
        chunks.append(block)
        total += len(block)
        if total > MAX_JSON_BYTES:
            raise ProgressStoreError("MD08_PROGRESS_PAYLOAD_TOO_LARGE")
        remaining = MAX_JSON_BYTES + 1 - total
    raw = b"".join(chunks)
    if len(raw) > MAX_JSON_BYTES:
        raise ProgressStoreError("MD08_PROGRESS_PAYLOAD_TOO_LARGE")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT") from exc
    if type(data) is not dict:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    return data


def read_state_snapshot_readonly(directory: Path) -> StoreState | None:
    """MD08D/status read path: validate existing atomic state without writes.

    - Never mkdir, never create ``md08-state.lock``, never rewrite state.
    - Opens lock/state with ``O_RDONLY|O_NOFOLLOW(|O_NONBLOCK)`` and validates
      via ``fstat`` on the open FD (regular/0600/owner/size).
    - Reuses ``_state_from_dict`` after JSON decode (same schema invariants).
    - Optional shared flock on an *existing* lock FD only. Writer ``LOCK_EX``
      ⇒ ``MD08_PROGRESS_LOCK_BUSY`` (non-blocking).
    - Missing state file with a valid private directory ⇒ ``None`` (no job).
    - Dangling symlink / FIFO / permission errors are raised — never NO_JOB.
    Does not change C1/C2/C3 write or exclusive-lock contracts on
    ``Md08ProgressStore``.
    """
    path = Path(directory)
    if not path.is_absolute():
        raise ProgressStoreError("MD08_PROGRESS_PATH_NOT_ABSOLUTE")
    try:
        path.lstat()
    except FileNotFoundError as exc:
        raise ProgressStoreError("MD08_PROGRESS_PATH_MISSING") from exc
    except OSError as exc:
        raise ProgressStoreError("MD08_PROGRESS_READ_FAILED") from exc
    try:
        _private_dir(path)
    except ProgressStoreError:
        raise
    except OSError as exc:
        raise ProgressStoreError("MD08_PROGRESS_READ_FAILED") from exc

    lock_path = path / STATE_LOCK_FILE
    lock_fd: int | None = None
    try:
        lock_fd, _lock_info = _open_private_readonly_file(lock_path)
    except FileNotFoundError:
        lock_fd = None
    except ProgressStoreError:
        raise

    if lock_fd is not None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(lock_fd)
            lock_fd = None
            raise ProgressStoreError("MD08_PROGRESS_LOCK_BUSY") from exc
        except OSError as exc:
            os.close(lock_fd)
            lock_fd = None
            raise ProgressStoreError("MD08_PROGRESS_READ_FAILED") from exc

    try:
        state_path = path / STATE_FILE
        try:
            state_fd, state_info = _open_private_readonly_file(state_path)
        except FileNotFoundError:
            return None
        try:
            payload = _read_json_from_fd(state_fd, size_hint=state_info.st_size)
            return _state_from_dict(payload)
        finally:
            os.close(state_fd)
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


__all__ = (
    "ConflictFailureRef",
    "DbCommitProof",
    "HttpIntentPhase",
    "JOB_FILE",
    "JOB_LOCK_FILE",
    "JobRecord",
    "MAX_HTTP_WINDOW_REPLAYS",
    "MAX_SAME_WINDOW_RESUME",
    "Md08ProgressStore",
    "PEER_STOP_REASON",
    "PROGRESS_PREFIX",
    "ProgressRecord",
    "ProgressStoreError",
    "STATE_FILE",
    "STATE_LOCK_FILE",
    "STORE_POLICY_VERSION",
    "StoreState",
    "WAIT_PAUSE_REASONS",
    "instrument_key",
    "read_state_snapshot_readonly",
)
