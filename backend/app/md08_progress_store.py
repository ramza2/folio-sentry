"""MD08B1: durable long-history job/progress store (offline, no DB/HTTP).

Atomic temp → fsync → rename → parent-dir fsync. Progress advances only when
the caller supplies an explicit DB-commit proof for the current window.
Crash without advance ⇒ same-window idempotent replay under resume limits.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
from typing import Any, Literal, Mapping, Sequence
from uuid import UUID

from app.md08_long_history_planner import (
    CalendarWindow,
    InstrumentPlan,
    JobApprovalScope,
    PilotApproval,
    POLICY_VERSION as PLANNER_POLICY,
    TargetDepth,
    validate_pilot_approval,
)

STORE_POLICY_VERSION = "MD08B1_PROGRESS_V1"
JOB_FILE = "md08-job.json"
JOB_LOCK_FILE = "md08-job.lock"
PROGRESS_PREFIX = "md08-progress-"
MAX_SAME_WINDOW_RESUME = 3
MAX_JSON_BYTES = 65536

JobState = Literal[
    "PENDING",
    "RUNNING",
    "PAUSED",
    "FAILED",
    "CANCELLED",
    "PROCESSING_COMPLETE",
    "COVERAGE_UNVERIFIED_STOP",
]
InstrumentState = Literal[
    "PENDING",
    "RUNNING",
    "PAUSED",
    "FAILED",
    "CANCELLED",
    "PROCESSING_COMPLETE",
    "COVERAGE_UNVERIFIED_STOP",
]

_TERMINAL = frozenset({
    "FAILED", "CANCELLED", "PROCESSING_COMPLETE", "COVERAGE_UNVERIFIED_STOP",
})


class ProgressStoreError(ValueError):
    """Fixed error code only; never OHLCV, secrets, or upstream bodies."""


@dataclass(frozen=True, slots=True)
class DbCommitProof:
    """Caller asserts the window's DB transaction committed. Store does not talk to DB."""

    instrument_key: str
    window_start: date
    window_end: date
    committed: Literal[True] = True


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


def instrument_key(market: str, symbol: str) -> str:
    if market not in ("KR", "US") or not isinstance(symbol, str) or not symbol:
        raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
    return f"{market}:{symbol}"


def _utc_now_iso(clock) -> str:
    now = clock()
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ProgressStoreError("MD08_PROGRESS_CLOCK_INVALID")
    return now.astimezone(timezone.utc).isoformat()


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
    if not isinstance(data, dict):
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    return data


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT") from exc


def _job_from_dict(data: Mapping[str, Any]) -> JobRecord:
    try:
        keys = tuple(data["instrument_keys"])
        job = JobRecord(
            job_id=str(data["job_id"]),
            approval_id=str(data["approval_id"]),
            approval_scope=data["approval_scope"],  # type: ignore[arg-type]
            target_depth=data["target_depth"],  # type: ignore[arg-type]
            instrument_keys=keys,
            state=data["state"],  # type: ignore[arg-type]
            created_at=str(data["created_at"]),
            updated_at=str(data["updated_at"]),
            pause_reason=data.get("pause_reason"),
            coverage_verified=False,
            history_end_proven=False,
            processing_complete=bool(data["processing_complete"]),
            policy_version=str(data["policy_version"]),
            planner_policy_version=str(data["planner_policy_version"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT") from exc
    if job.coverage_verified is not False or job.history_end_proven is not False:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    if job.policy_version != STORE_POLICY_VERSION:
        raise ProgressStoreError("MD08_PROGRESS_POLICY_MISMATCH")
    if job.approval_scope != "PILOT_1Y_005930_AAPL" or job.target_depth != "1Y":
        raise ProgressStoreError("MD08_PROGRESS_APPROVAL_SCOPE_FIXED")
    if job.allow_auto_depth_expansion is not False:
        raise ProgressStoreError("MD08_PROGRESS_APPROVAL_SCOPE_FIXED")
    return job


def _progress_from_dict(data: Mapping[str, Any]) -> ProgressRecord:
    try:
        windows = tuple((str(a), str(b)) for a, b in data["windows"])
        record = ProgressRecord(
            job_id=str(data["job_id"]),
            instrument_key=str(data["instrument_key"]),
            market=str(data["market"]),
            symbol=str(data["symbol"]),
            target_start=str(data["target_start"]),
            target_end=str(data["target_end"]),
            windows=windows,
            next_window_index=int(data["next_window_index"]),
            windows_done=int(data["windows_done"]),
            state=data["state"],  # type: ignore[arg-type]
            same_window_resume_count=int(data["same_window_resume_count"]),
            inserted_count=int(data["inserted_count"]),
            unchanged_count=int(data["unchanged_count"]),
            conflict_count=int(data["conflict_count"]),
            unverified_coverage=bool(data["unverified_coverage"]),
            last_pause_reason=data.get("last_pause_reason"),
            coverage_verified=False,
            history_end_proven=False,
            processing_complete=bool(data["processing_complete"]),
            updated_at=str(data["updated_at"]),
            policy_version=str(data["policy_version"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT") from exc
    if record.policy_version != STORE_POLICY_VERSION:
        raise ProgressStoreError("MD08_PROGRESS_POLICY_MISMATCH")
    if record.coverage_verified is not False or record.history_end_proven is not False:
        raise ProgressStoreError("MD08_PROGRESS_CORRUPT")
    return record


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
    }


class Md08ProgressStore:
    """Private per-directory job/progress files with exclusive flock guard."""

    def __init__(self, directory: Path, *, clock=None):
        self._dir = Path(directory)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if not self._dir.exists():
            self._dir.mkdir(mode=0o700)
        _private_dir(self._dir)

    def _lock_fd(self):
        path = self._dir / JOB_LOCK_FILE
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
        fd = self._lock_fd()
        try:
            return fn()
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _progress_name(self, key: str) -> str:
        # Keep filename opaque-safe: market:symbol → market_symbol
        safe = key.replace(":", "_")
        if not safe.replace("_", "").isalnum():
            raise ProgressStoreError("MD08_PROGRESS_INSTRUMENT_KEY_INVALID")
        return f"{PROGRESS_PREFIX}{safe}.json"

    def create_job(
        self,
        *,
        approval: PilotApproval,
        plans: Sequence[InstrumentPlan],
        job_id: str | None = None,
    ) -> JobRecord:
        validate_pilot_approval(approval)
        if len(plans) != 2:
            raise ProgressStoreError("MD08_PROGRESS_PILOT_REQUIRES_TWO_PLANS")
        keys = []
        for plan in plans:
            if not isinstance(plan, InstrumentPlan):
                raise ProgressStoreError("MD08_PROGRESS_PLAN_INVALID")
            if plan.target_depth != "1Y" or plan.coverage_verified is not False:
                raise ProgressStoreError("MD08_PROGRESS_PLAN_INVALID")
            keys.append(instrument_key(plan.market, plan.symbol))
        if tuple(sorted(keys)) != tuple(sorted(
            instrument_key(m, s) for m, s in approval.approved_instruments
        )):
            raise ProgressStoreError("MD08_PROGRESS_PLAN_APPROVAL_MISMATCH")

        def body():
            if (self._dir / JOB_FILE).exists():
                raise ProgressStoreError("MD08_PROGRESS_JOB_EXISTS")
            now = _utc_now_iso(self._clock)
            jid = job_id or str(UUID(bytes=secrets.token_bytes(16)))
            job = JobRecord(
                job_id=jid,
                approval_id=approval.approval_id,
                approval_scope=approval.scope,
                target_depth="1Y",
                instrument_keys=tuple(keys),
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
            _atomic_write(self._dir, JOB_FILE, _job_to_dict(job))
            for plan in plans:
                key = instrument_key(plan.market, plan.symbol)
                windows = tuple(
                    (w.start.isoformat(), w.end.isoformat()) for w in plan.windows
                )
                progress = ProgressRecord(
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
                )
                _atomic_write(self._dir, self._progress_name(key), _progress_to_dict(progress))
            return job

        return self._with_lock(body)

    def load_job(self) -> JobRecord:
        return self._with_lock(lambda: _job_from_dict(_read_json(self._dir / JOB_FILE)))

    def load_progress(self, key: str) -> ProgressRecord:
        name = self._progress_name(key)
        return self._with_lock(lambda: _progress_from_dict(_read_json(self._dir / name)))

    def current_window(self, key: str) -> CalendarWindow | None:
        progress = self.load_progress(key)
        if progress.next_window_index >= len(progress.windows):
            return None
        start_s, end_s = progress.windows[progress.next_window_index]
        return CalendarWindow(_parse_date(start_s), _parse_date(end_s))

    def _update_job(self, mutate) -> JobRecord:
        job = _job_from_dict(_read_json(self._dir / JOB_FILE))
        job = mutate(job)
        _atomic_write(self._dir, JOB_FILE, _job_to_dict(job))
        return job

    def _update_progress(self, key: str, mutate) -> ProgressRecord:
        name = self._progress_name(key)
        progress = _progress_from_dict(_read_json(self._dir / name))
        progress = mutate(progress)
        _atomic_write(self._dir, name, _progress_to_dict(progress))
        return progress

    def _sync_open_instruments(self, job: JobRecord, instrument_state: InstrumentState,
                               *, pause_reason: str | None = None) -> None:
        now = _utc_now_iso(self._clock)
        for key in job.instrument_keys:
            prog = _progress_from_dict(_read_json(self._dir / self._progress_name(key)))
            if prog.state in _TERMINAL or prog.processing_complete:
                continue

            def mutate(p: ProgressRecord, _state=instrument_state,
                       _reason=pause_reason) -> ProgressRecord:
                return ProgressRecord(
                    job_id=p.job_id,
                    instrument_key=p.instrument_key,
                    market=p.market,
                    symbol=p.symbol,
                    target_start=p.target_start,
                    target_end=p.target_end,
                    windows=p.windows,
                    next_window_index=p.next_window_index,
                    windows_done=p.windows_done,
                    state=_state,
                    same_window_resume_count=p.same_window_resume_count,
                    inserted_count=p.inserted_count,
                    unchanged_count=p.unchanged_count,
                    conflict_count=p.conflict_count,
                    unverified_coverage=p.unverified_coverage,
                    last_pause_reason=_reason if _state == "PAUSED" else p.last_pause_reason,
                    coverage_verified=False,
                    history_end_proven=False,
                    processing_complete=False,
                    updated_at=now,
                    policy_version=p.policy_version,
                )

            self._update_progress(key, mutate)

    def transition_job(self, new_state: JobState, *, reason: str | None = None) -> JobRecord:
        def body():
            job = _job_from_dict(_read_json(self._dir / JOB_FILE))
            allowed = _allowed_job_transition(job.state, new_state)
            if not allowed:
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            if new_state == "PROCESSING_COMPLETE":
                for key in job.instrument_keys:
                    prog = _progress_from_dict(
                        _read_json(self._dir / self._progress_name(key))
                    )
                    if not prog.processing_complete:
                        raise ProgressStoreError("MD08_PROGRESS_INSTRUMENTS_INCOMPLETE")
            if new_state == "RUNNING" and job.state in ("PENDING", "PAUSED"):
                self._sync_open_instruments(job, "RUNNING")
            elif new_state == "PAUSED":
                self._sync_open_instruments(job, "PAUSED", pause_reason=reason)
            elif new_state == "CANCELLED":
                self._sync_open_instruments(job, "CANCELLED", pause_reason=reason)

            def mutate(current: JobRecord) -> JobRecord:
                now = _utc_now_iso(self._clock)
                return JobRecord(
                    job_id=current.job_id,
                    approval_id=current.approval_id,
                    approval_scope=current.approval_scope,
                    target_depth=current.target_depth,
                    instrument_keys=current.instrument_keys,
                    state=new_state,
                    created_at=current.created_at,
                    updated_at=now,
                    pause_reason=reason if new_state in ("PAUSED", "CANCELLED", "FAILED") else None,
                    coverage_verified=False,
                    history_end_proven=False,
                    processing_complete=(new_state == "PROCESSING_COMPLETE"),
                    policy_version=current.policy_version,
                    planner_policy_version=current.planner_policy_version,
                )

            return self._update_job(mutate)
        return self._with_lock(body)

    def cancel(self, *, reason: str = "MD08_CANCELLED_BY_OWNER") -> JobRecord:
        return self.transition_job("CANCELLED", reason=reason)

    def pause(self, *, reason: str) -> JobRecord:
        if not isinstance(reason, str) or not reason:
            raise ProgressStoreError("MD08_PROGRESS_PAUSE_REASON_INVALID")
        return self.transition_job("PAUSED", reason=reason)

    def resume(self) -> JobRecord:
        """Resume a paused/pending job. Same-window replay when progress not advanced."""
        def body():
            job = _job_from_dict(_read_json(self._dir / JOB_FILE))
            if job.state not in ("PENDING", "PAUSED"):
                raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
            # Same-window resume limits: every PAUSED→RUNNING replay of an
            # unfinished window increments; first PENDING start does not.
            for key in job.instrument_keys:
                prog = _progress_from_dict(_read_json(self._dir / self._progress_name(key)))
                if prog.state in _TERMINAL or prog.processing_complete:
                    continue
                replay = prog.state == "PAUSED" or (
                    prog.state == "RUNNING" and job.state == "PAUSED"
                )
                if replay and prog.same_window_resume_count >= MAX_SAME_WINDOW_RESUME:
                    raise ProgressStoreError("MD08_PROGRESS_RESUME_LIMIT")

                def bump(p: ProgressRecord, _replay=replay) -> ProgressRecord:
                    return ProgressRecord(
                        job_id=p.job_id,
                        instrument_key=p.instrument_key,
                        market=p.market,
                        symbol=p.symbol,
                        target_start=p.target_start,
                        target_end=p.target_end,
                        windows=p.windows,
                        next_window_index=p.next_window_index,
                        windows_done=p.windows_done,
                        state="RUNNING",
                        same_window_resume_count=(
                            p.same_window_resume_count + 1 if _replay else p.same_window_resume_count
                        ),
                        inserted_count=p.inserted_count,
                        unchanged_count=p.unchanged_count,
                        conflict_count=p.conflict_count,
                        unverified_coverage=p.unverified_coverage,
                        last_pause_reason=None,
                        coverage_verified=False,
                        history_end_proven=False,
                        processing_complete=False,
                        updated_at=_utc_now_iso(self._clock),
                        policy_version=p.policy_version,
                    )

                self._update_progress(key, bump)
            return self._update_job(lambda j: JobRecord(
                job_id=j.job_id,
                approval_id=j.approval_id,
                approval_scope=j.approval_scope,
                target_depth=j.target_depth,
                instrument_keys=j.instrument_keys,
                state="RUNNING",
                created_at=j.created_at,
                updated_at=_utc_now_iso(self._clock),
                pause_reason=None,
                coverage_verified=False,
                history_end_proven=False,
                processing_complete=False,
                policy_version=j.policy_version,
                planner_policy_version=j.planner_policy_version,
            ))
        return self._with_lock(body)

    def mark_unverified_coverage_stop(self, key: str, *, reason: str) -> ProgressRecord:
        def body():
            def mutate(p: ProgressRecord) -> ProgressRecord:
                if p.state in _TERMINAL and p.state != "COVERAGE_UNVERIFIED_STOP":
                    raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
                return ProgressRecord(
                    job_id=p.job_id,
                    instrument_key=p.instrument_key,
                    market=p.market,
                    symbol=p.symbol,
                    target_start=p.target_start,
                    target_end=p.target_end,
                    windows=p.windows,
                    next_window_index=p.next_window_index,
                    windows_done=p.windows_done,
                    state="COVERAGE_UNVERIFIED_STOP",
                    same_window_resume_count=p.same_window_resume_count,
                    inserted_count=p.inserted_count,
                    unchanged_count=p.unchanged_count,
                    conflict_count=p.conflict_count,
                    unverified_coverage=True,
                    last_pause_reason=reason,
                    coverage_verified=False,
                    history_end_proven=False,
                    processing_complete=False,
                    updated_at=_utc_now_iso(self._clock),
                    policy_version=p.policy_version,
                )
            progress = self._update_progress(key, mutate)
            self._update_job(lambda j: JobRecord(
                job_id=j.job_id,
                approval_id=j.approval_id,
                approval_scope=j.approval_scope,
                target_depth=j.target_depth,
                instrument_keys=j.instrument_keys,
                state="COVERAGE_UNVERIFIED_STOP",
                created_at=j.created_at,
                updated_at=_utc_now_iso(self._clock),
                pause_reason=reason,
                coverage_verified=False,
                history_end_proven=False,
                processing_complete=False,
                policy_version=j.policy_version,
                planner_policy_version=j.planner_policy_version,
            ))
            return progress
        return self._with_lock(body)

    def fail_instrument(self, key: str, *, reason: str) -> ProgressRecord:
        def body():
            def mutate(p: ProgressRecord) -> ProgressRecord:
                return ProgressRecord(
                    job_id=p.job_id,
                    instrument_key=p.instrument_key,
                    market=p.market,
                    symbol=p.symbol,
                    target_start=p.target_start,
                    target_end=p.target_end,
                    windows=p.windows,
                    next_window_index=p.next_window_index,
                    windows_done=p.windows_done,
                    state="FAILED",
                    same_window_resume_count=p.same_window_resume_count,
                    inserted_count=p.inserted_count,
                    unchanged_count=p.unchanged_count,
                    conflict_count=p.conflict_count,
                    unverified_coverage=p.unverified_coverage,
                    last_pause_reason=reason,
                    coverage_verified=False,
                    history_end_proven=False,
                    processing_complete=False,
                    updated_at=_utc_now_iso(self._clock),
                    policy_version=p.policy_version,
                )
            progress = self._update_progress(key, mutate)
            self._update_job(lambda j: JobRecord(
                job_id=j.job_id,
                approval_id=j.approval_id,
                approval_scope=j.approval_scope,
                target_depth=j.target_depth,
                instrument_keys=j.instrument_keys,
                state="FAILED",
                created_at=j.created_at,
                updated_at=_utc_now_iso(self._clock),
                pause_reason=reason,
                coverage_verified=False,
                history_end_proven=False,
                processing_complete=False,
                policy_version=j.policy_version,
                planner_policy_version=j.planner_policy_version,
            ))
            return progress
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
        """Advance next window ONLY after caller asserts DB commit for current window."""
        if not isinstance(proof, DbCommitProof) or proof.committed is not True:
            raise ProgressStoreError("MD08_PROGRESS_COMMIT_PROOF_REQUIRED")
        if proof.instrument_key != key:
            raise ProgressStoreError("MD08_PROGRESS_COMMIT_PROOF_MISMATCH")
        if conflict and (inserted or unchanged):
            raise ProgressStoreError("MD08_PROGRESS_CONFLICT_COUNTS_INVALID")

        def body():
            def mutate(p: ProgressRecord) -> ProgressRecord:
                if p.state in ("CANCELLED", "FAILED", "COVERAGE_UNVERIFIED_STOP"):
                    raise ProgressStoreError("MD08_PROGRESS_INVALID_TRANSITION")
                if p.next_window_index >= len(p.windows):
                    raise ProgressStoreError("MD08_PROGRESS_NO_CURRENT_WINDOW")
                start_s, end_s = p.windows[p.next_window_index]
                if proof.window_start != _parse_date(start_s) \
                        or proof.window_end != _parse_date(end_s):
                    raise ProgressStoreError("MD08_PROGRESS_COMMIT_PROOF_MISMATCH")
                if conflict:
                    # Conflict stops the instrument; do not advance the cursor.
                    return ProgressRecord(
                        job_id=p.job_id,
                        instrument_key=p.instrument_key,
                        market=p.market,
                        symbol=p.symbol,
                        target_start=p.target_start,
                        target_end=p.target_end,
                        windows=p.windows,
                        next_window_index=p.next_window_index,
                        windows_done=p.windows_done,
                        state="FAILED",
                        same_window_resume_count=p.same_window_resume_count,
                        inserted_count=p.inserted_count,
                        unchanged_count=p.unchanged_count,
                        conflict_count=p.conflict_count + conflict,
                        unverified_coverage=p.unverified_coverage or unverified_coverage,
                        last_pause_reason="MD08_PRICE_BAR_CONFLICT_NEEDS_REVIEW",
                        coverage_verified=False,
                        history_end_proven=False,
                        processing_complete=False,
                        updated_at=_utc_now_iso(self._clock),
                        policy_version=p.policy_version,
                    )
                next_index = p.next_window_index + 1
                done = p.windows_done + 1
                complete = next_index >= len(p.windows)
                return ProgressRecord(
                    job_id=p.job_id,
                    instrument_key=p.instrument_key,
                    market=p.market,
                    symbol=p.symbol,
                    target_start=p.target_start,
                    target_end=p.target_end,
                    windows=p.windows,
                    next_window_index=next_index,
                    windows_done=done,
                    state="PROCESSING_COMPLETE" if complete else "RUNNING",
                    same_window_resume_count=0,
                    inserted_count=p.inserted_count + inserted,
                    unchanged_count=p.unchanged_count + unchanged,
                    conflict_count=p.conflict_count,
                    unverified_coverage=p.unverified_coverage or unverified_coverage,
                    last_pause_reason=None,
                    coverage_verified=False,
                    history_end_proven=False,
                    processing_complete=complete,
                    updated_at=_utc_now_iso(self._clock),
                    policy_version=p.policy_version,
                )
            progress = self._update_progress(key, mutate)
            if progress.state == "FAILED":
                self._update_job(lambda j: JobRecord(
                    job_id=j.job_id,
                    approval_id=j.approval_id,
                    approval_scope=j.approval_scope,
                    target_depth=j.target_depth,
                    instrument_keys=j.instrument_keys,
                    state="FAILED",
                    created_at=j.created_at,
                    updated_at=_utc_now_iso(self._clock),
                    pause_reason="MD08_PRICE_BAR_CONFLICT_NEEDS_REVIEW",
                    coverage_verified=False,
                    history_end_proven=False,
                    processing_complete=False,
                    policy_version=j.policy_version,
                    planner_policy_version=j.planner_policy_version,
                ))
            elif progress.processing_complete:
                # Promote job only when all instruments finished processing.
                all_done = True
                for other in _job_from_dict(_read_json(self._dir / JOB_FILE)).instrument_keys:
                    prog = _progress_from_dict(
                        _read_json(self._dir / self._progress_name(other))
                    )
                    if not prog.processing_complete:
                        all_done = False
                        break
                if all_done:
                    self._update_job(lambda j: JobRecord(
                        job_id=j.job_id,
                        approval_id=j.approval_id,
                        approval_scope=j.approval_scope,
                        target_depth=j.target_depth,
                        instrument_keys=j.instrument_keys,
                        state="PROCESSING_COMPLETE",
                        created_at=j.created_at,
                        updated_at=_utc_now_iso(self._clock),
                        pause_reason=None,
                        coverage_verified=False,
                        history_end_proven=False,
                        processing_complete=True,
                        policy_version=j.policy_version,
                        planner_policy_version=j.planner_policy_version,
                    ))
            return progress
        return self._with_lock(body)


def _allowed_job_transition(current: JobState, new: JobState) -> bool:
    if current == new:
        return True
    graph = {
        "PENDING": {"RUNNING", "PAUSED", "CANCELLED", "FAILED"},
        "RUNNING": {"PAUSED", "FAILED", "CANCELLED", "PROCESSING_COMPLETE",
                    "COVERAGE_UNVERIFIED_STOP"},
        "PAUSED": {"RUNNING", "CANCELLED", "FAILED", "COVERAGE_UNVERIFIED_STOP"},
        "FAILED": set(),
        "CANCELLED": set(),
        "PROCESSING_COMPLETE": set(),
        "COVERAGE_UNVERIFIED_STOP": set(),
    }
    return new in graph.get(current, set())


# Re-export planner validation error for callers that only import the store.
__all__ = (
    "DbCommitProof",
    "JobRecord",
    "MAX_SAME_WINDOW_RESUME",
    "Md08ProgressStore",
    "PROGRESS_PREFIX",
    "ProgressRecord",
    "ProgressStoreError",
    "STORE_POLICY_VERSION",
    "instrument_key",
)
