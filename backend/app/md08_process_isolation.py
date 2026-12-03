"""MD08C3: collector process isolation + hard timeout (TERM → KILL).

Parent never releases shared flocks while a cancel-unresponsive worker remains
alive. Confirms process-group exit before returning. After parent crash/timeout,
durable HTTP intent is preserved — only explicit recover/resume may continue.
No auto-retry.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import signal
import subprocess
import sys
import time
from typing import Callable, Literal, Mapping, Sequence

POLICY_VERSION = "MD08C3_PROCESS_ISOLATION_V1"
DEFAULT_HARD_TIMEOUT_SECONDS = 120.0
DEFAULT_TERM_GRACE_SECONDS = 5.0
DEFAULT_KILL_WAIT_SECONDS = 10.0
C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED: Literal[True] = True


class ProcessIsolationError(RuntimeError):
    """Fixed error code only; never secrets or upstream bodies."""


@dataclass(frozen=True, slots=True)
class ProcessRunResult:
    exit_code: int
    timed_out: bool
    term_sent: bool
    kill_sent: bool
    child_exited: bool
    process_group_exited: bool
    stdout: str
    # Never includes stderr payloads that might leak secrets — counts/codes only.
    status_code: str


def _require_positive(value: float, code: str) -> float:
    if type(value) not in (int, float) or value != value:
        raise ProcessIsolationError(code)
    if value == float("inf") or value == float("-inf") or value <= 0:
        raise ProcessIsolationError(code)
    return float(value)


def _pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but we cannot signal — treat as still alive (fail closed).
        return True


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def run_with_hard_timeout(
    argv: Sequence[str],
    *,
    hard_timeout_seconds: float = DEFAULT_HARD_TIMEOUT_SECONDS,
    term_grace_seconds: float = DEFAULT_TERM_GRACE_SECONDS,
    kill_wait_seconds: float = DEFAULT_KILL_WAIT_SECONDS,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    mono_clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    new_session: bool = True,
) -> ProcessRunResult:
    """Spawn child in its own session/process group; enforce hard timeout.

    On overrun: SIGTERM process group → grace → SIGKILL → wait until exit.
    Raises if the group cannot be confirmed dead (flock safety).
    """
    timeout = _require_positive(hard_timeout_seconds, "MD08_C3_HARD_TIMEOUT_INVALID")
    grace = _require_positive(term_grace_seconds, "MD08_C3_TERM_GRACE_INVALID")
    kill_wait = _require_positive(kill_wait_seconds, "MD08_C3_KILL_WAIT_INVALID")
    if not argv or not all(isinstance(a, str) and a for a in argv):
        raise ProcessIsolationError("MD08_C3_ARGV_INVALID")

    popen_kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,  # never capture stderr (may leak)
        "text": True,
        "env": dict(env) if env is not None else None,
        "cwd": cwd,
    }
    if new_session:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(list(argv), **popen_kwargs)  # type: ignore[arg-type]
    pid = proc.pid
    try:
        pgid = os.getpgid(pid) if new_session else pid
    except ProcessLookupError:
        pgid = pid

    term_sent = False
    kill_sent = False
    timed_out = False
    deadline = mono_clock() + timeout
    stdout_data = ""

    def _wait(seconds: float) -> int | None:
        try:
            return proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            return None

    # Poll until exit or hard deadline.
    while True:
        remaining = deadline - mono_clock()
        if remaining <= 0:
            timed_out = True
            break
        code = _wait(min(0.1, remaining))
        if code is not None:
            stdout_data = proc.stdout.read() if proc.stdout else ""
            child_dead = not _pid_alive(pid)
            group_dead = (not new_session) or (not _pgid_alive(pgid))
            if not child_dead or (new_session and not group_dead):
                # Must not return while orphans may hold flocks.
                raise ProcessIsolationError("MD08_C3_ORPHAN_STILL_ALIVE")
            status = "OK" if code == 0 else "CHILD_NONZERO"
            if timed_out:
                status = "HARD_TIMEOUT"
            return ProcessRunResult(
                exit_code=code,
                timed_out=False,
                term_sent=False,
                kill_sent=False,
                child_exited=True,
                process_group_exited=True,
                stdout=stdout_data.strip(),
                status_code=status,
            )

    # Hard timeout path: TERM → grace → KILL → confirm exit.
    timed_out = True
    try:
        if new_session:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
        term_sent = True
    except ProcessLookupError:
        term_sent = True

    term_deadline = mono_clock() + grace
    while mono_clock() < term_deadline:
        if _wait(0.05) is not None and not _pid_alive(pid):
            break
        sleeper(0.02)

    if _pid_alive(pid) or (new_session and _pgid_alive(pgid)):
        try:
            if new_session:
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
            kill_sent = True
        except ProcessLookupError:
            kill_sent = True

    kill_deadline = mono_clock() + kill_wait
    while mono_clock() < kill_deadline:
        if _wait(0.05) is not None:
            break
        if not _pid_alive(pid) and (not new_session or not _pgid_alive(pgid)):
            break
        sleeper(0.02)

    # Final confirmation — never release flock responsibility while alive.
    if _pid_alive(pid) or (new_session and _pgid_alive(pgid)):
        raise ProcessIsolationError("MD08_C3_CANCEL_UNRESPONSIVE_WORKER_ALIVE")

    try:
        exit_code = proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired as exc:
        raise ProcessIsolationError("MD08_C3_CANCEL_UNRESPONSIVE_WORKER_ALIVE") from exc

    stdout_data = proc.stdout.read() if proc.stdout else ""
    return ProcessRunResult(
        exit_code=exit_code if exit_code is not None else -9,
        timed_out=True,
        term_sent=term_sent,
        kill_sent=kill_sent,
        child_exited=True,
        process_group_exited=True,
        stdout=stdout_data.strip(),
        status_code="HARD_TIMEOUT",
    )


def assert_flock_not_released_while_worker_alive(
    *,
    worker_alive: bool,
    flock_release_attempted: bool,
) -> None:
    """Safety assertion used by runtime/tests: forbid flock release mid-worker."""
    if worker_alive and flock_release_attempted:
        raise ProcessIsolationError("MD08_C3_FLOCK_RELEASE_WHILE_WORKER_ALIVE")


def python_module_argv(module: str, *args: str) -> list[str]:
    if not module or any(not isinstance(a, str) for a in args):
        raise ProcessIsolationError("MD08_C3_ARGV_INVALID")
    return [sys.executable, "-m", module, *args]


__all__ = (
    "C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED",
    "DEFAULT_HARD_TIMEOUT_SECONDS",
    "DEFAULT_KILL_WAIT_SECONDS",
    "DEFAULT_TERM_GRACE_SECONDS",
    "POLICY_VERSION",
    "ProcessIsolationError",
    "ProcessRunResult",
    "assert_flock_not_released_while_worker_alive",
    "python_module_argv",
    "run_with_hard_timeout",
)
