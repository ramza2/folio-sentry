"""MD08C3: collector process isolation + hard timeout (TERM → KILL).

Parent never releases shared flocks while a cancel-unresponsive worker remains
alive. Confirms process-group exit (including descendants) before returning.
Parent SIGTERM/SIGKILL handlers kill the child group first. Linux PR_SET_PDEATHSIG
binds child death to parent death. Stdout is size-capped. After parent
crash/timeout, durable HTTP intent is preserved — explicit recover only.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, Literal, Mapping, Sequence

from app.md08_execution_safety import MD06_HEADROOM_SECONDS

POLICY_VERSION = "MD08C3_PROCESS_ISOLATION_V3"
# Must leave MD06 headroom; user override cannot expand past this ceiling.
MAX_HARD_TIMEOUT_SECONDS = min(90.0, float(MD06_HEADROOM_SECONDS) - 30.0)
DEFAULT_HARD_TIMEOUT_SECONDS = min(60.0, MAX_HARD_TIMEOUT_SECONDS)
DEFAULT_TERM_GRACE_SECONDS = 5.0
MAX_TERM_GRACE_SECONDS = 5.0
DEFAULT_KILL_WAIT_SECONDS = 10.0
MAX_KILL_WAIT_SECONDS = 15.0
MAX_STDOUT_BYTES = 64 * 1024
C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED: Literal[True] = True
# Full cgroup containment is NOT proven in Cloud CI — MiniPC preflight required.
C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD: Literal[False] = False
C3_MINIPC_CGROUP_PREFLIGHT_REQUIRED: Literal[True] = True
_PR_SET_PDEATHSIG = 1
# Child exits with this code from preexec if PR_SET_PDEATHSIG fails (fail closed).
PDEATHSIG_SETUP_FAILED_EXIT = 79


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
    status_code: str
    parent_signal: str | None = None
    stdout_truncated: bool = False
    pdeathsig_requested: bool = False


def _require_positive(value: float, code: str) -> float:
    if type(value) not in (int, float) or value != value:
        raise ProcessIsolationError(code)
    if value == float("inf") or value == float("-inf") or value <= 0:
        raise ProcessIsolationError(code)
    return float(value)


def clamp_hard_timeout_seconds(value: float) -> float:
    """Clamp requested timeout into (0, MAX_HARD_TIMEOUT_SECONDS]."""
    seconds = _require_positive(value, "MD08_C3_HARD_TIMEOUT_INVALID")
    if seconds > MAX_HARD_TIMEOUT_SECONDS:
        raise ProcessIsolationError("MD08_C3_HARD_TIMEOUT_EXCEEDS_MD06_HEADROOM")
    return seconds


def clamp_term_grace_seconds(value: float) -> float:
    seconds = _require_positive(value, "MD08_C3_TERM_GRACE_INVALID")
    if seconds > MAX_TERM_GRACE_SECONDS:
        raise ProcessIsolationError("MD08_C3_TERM_GRACE_EXCEEDS_MAX")
    return seconds


def clamp_kill_wait_seconds(value: float) -> float:
    seconds = _require_positive(value, "MD08_C3_KILL_WAIT_INVALID")
    if seconds > MAX_KILL_WAIT_SECONDS:
        raise ProcessIsolationError("MD08_C3_KILL_WAIT_EXCEEDS_MAX")
    return seconds


def _pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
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


def _process_group_has_members(pgid: int, *, exclude_pid: int | None = None) -> bool:
    """True if any live process (incl. descendants) still belongs to pgid."""
    if pgid <= 0:
        return False
    if _pgid_alive(pgid):
        # killpg(0) succeeds if any member exists; also scan /proc for orphans.
        pass
    proc_root = "/proc"
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return _pgid_alive(pgid)
    found = False
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if exclude_pid is not None and pid == exclude_pid:
            continue
        try:
            with open(f"{proc_root}/{pid}/stat", "r", encoding="utf-8") as stream:
                # pid (comm) state ppid pgrp ...
                body = stream.read()
            close = body.rfind(")")
            if close < 0:
                continue
            fields = body[close + 2 :].split()
            if len(fields) < 3:
                continue
            state = fields[0]
            if state == "Z":
                continue  # zombie — not a live flock holder
            pgrp = int(fields[2])  # state, ppid, pgrp
            if pgrp == pgid and _pid_alive(pid):
                found = True
                break
        except (OSError, ValueError, IndexError):
            continue
    if found:
        return True
    return _pgid_alive(pgid)


def _is_pid_namespace_init() -> bool:
    return os.getpid() == 1


def _reap_adopted_group_zombies(pgid: int, *, leader_pid: int) -> None:
    """Reap only owned, exited descendants in this worker's process group.

    Dedicated collector PID1 adopts orphan descendants. Never wait on the
    Popen leader (Popen owns its exit status), a live process, or another
    group's child. A failed/incomplete scan leaves the existing group check
    conservative; no success is inferred from a reaping attempt.
    """
    if pgid <= 0:
        return
    owner = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid in (owner, leader_pid):
            continue
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as stream:
                body = stream.read()
            close = body.rfind(")")
            if close < 0:
                continue
            fields = body[close + 2:].split()
            if len(fields) < 3:
                continue
            if fields[0] != "Z" or int(fields[1]) != owner or int(fields[2]) != pgid:
                continue
            os.waitpid(pid, os.WNOHANG)
        except (OSError, ValueError, IndexError):
            # Races with exit/reaping or inaccessible proc entries are not
            # evidence that the group is gone. The caller checks it again.
            continue


def _install_pdeathsig() -> bool:
    """Request SIGKILL when parent dies (Linux). Fail closed on error."""
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        # Capture parent before prctl. Comparing to 1 is wrong when the
        # supervisor is container PID1 (oneshot collector) — getppid()==1 is
        # then legitimate, not evidence of reparenting.
        parent_before = os.getppid()
        if libc.prctl(_PR_SET_PDEATHSIG, int(signal.SIGKILL)) != 0:
            return False
        # Parent-death race between fork and prctl: if reparented, die.
        if os.getppid() != parent_before:
            os.kill(os.getpid(), signal.SIGKILL)
        return True
    except Exception:
        return False


def _preexec_child() -> None:
    # Fail closed: do not exec worker without parent-death binding.
    if not _install_pdeathsig():
        os._exit(PDEATHSIG_SETUP_FAILED_EXIT)


def _drain_stdout(
    stream,
    *,
    max_bytes: int,
    box: dict[str, object],
) -> None:
    chunks: list[str] = []
    total = 0
    truncated = False
    try:
        while True:
            piece = stream.read(4096)
            if not piece:
                break
            if total >= max_bytes:
                truncated = True
                continue
            remain = max_bytes - total
            chunks.append(piece[:remain])
            total += min(len(piece), remain)
            if len(piece) > remain:
                truncated = True
    except Exception:
        pass
    box["stdout"] = "".join(chunks)
    box["truncated"] = truncated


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
    max_stdout_bytes: int = MAX_STDOUT_BYTES,
    pass_fds: Sequence[int] = (),
    require_pdeathsig: bool = True,
) -> ProcessRunResult:
    """Spawn child in its own session/process group; enforce hard timeout.

    On overrun or parent signal: SIGTERM process group → grace → SIGKILL →
    wait until group (incl. descendants) exits. Raises if group cannot be
    confirmed dead (flock safety). PDEATHSIG setup failure fail-closes.
    """
    timeout = clamp_hard_timeout_seconds(hard_timeout_seconds)
    grace = clamp_term_grace_seconds(term_grace_seconds)
    kill_wait = clamp_kill_wait_seconds(kill_wait_seconds)
    if type(max_stdout_bytes) is not int or max_stdout_bytes < 1:
        raise ProcessIsolationError("MD08_C3_STDOUT_LIMIT_INVALID")
    if not argv or not all(isinstance(a, str) and a for a in argv):
        raise ProcessIsolationError("MD08_C3_ARGV_INVALID")
    fds = tuple(int(f) for f in pass_fds)
    if any(f < 0 for f in fds):
        raise ProcessIsolationError("MD08_C3_PASS_FDS_INVALID")

    popen_kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "text": True,
        "env": dict(env) if env is not None else None,
        "cwd": cwd,
        "close_fds": True,
        "pass_fds": fds,
    }
    if new_session:
        popen_kwargs["start_new_session"] = True
    if require_pdeathsig:
        popen_kwargs["preexec_fn"] = _preexec_child

    proc = subprocess.Popen(list(argv), **popen_kwargs)  # type: ignore[arg-type]
    # Parent must close its copies of passed FDs after spawn.
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass
    pid = proc.pid
    try:
        pgid = os.getpgid(pid) if new_session else pid
    except ProcessLookupError:
        pgid = pid

    term_sent = False
    kill_sent = False
    timed_out = False
    parent_signal: str | None = None
    deadline = mono_clock() + timeout
    stdout_box: dict[str, object] = {"stdout": "", "truncated": False}
    drain = threading.Thread(
        target=_drain_stdout,
        args=(proc.stdout,),
        kwargs={"max_bytes": max_stdout_bytes, "box": stdout_box},
        name="md08c3-stdout-drain",
        daemon=True,
    )
    drain.start()

    prev_term = signal.getsignal(signal.SIGTERM)
    prev_int = signal.getsignal(signal.SIGINT)

    def _on_parent_signal(signum, _frame):
        nonlocal term_sent, kill_sent, parent_signal
        parent_signal = signal.Signals(signum).name
        try:
            if new_session:
                os.killpg(pgid, signal.SIGTERM)
            else:
                proc.terminate()
            term_sent = True
        except ProcessLookupError:
            term_sent = True
        # Escalation happens in the main wait loop.

    signal.signal(signal.SIGTERM, _on_parent_signal)
    signal.signal(signal.SIGINT, _on_parent_signal)

    def _wait(seconds: float) -> int | None:
        try:
            return proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            return None

    def _group_has_members() -> bool:
        if new_session and _is_pid_namespace_init():
            _reap_adopted_group_zombies(pgid, leader_pid=pid)
        return _process_group_has_members(pgid)

    def _escalate_and_reap() -> ProcessRunResult:
        nonlocal term_sent, kill_sent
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
            if _wait(0.05) is not None and not _group_has_members():
                break
            sleeper(0.02)

        if _group_has_members() or _pid_alive(pid):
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
            if _wait(0.05) is not None and not _group_has_members():
                break
            if not _pid_alive(pid) and not _group_has_members():
                break
            sleeper(0.02)

        if _pid_alive(pid) or _group_has_members():
            raise ProcessIsolationError("MD08_C3_CANCEL_UNRESPONSIVE_WORKER_ALIVE")

        try:
            exit_code = proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired as exc:
            raise ProcessIsolationError("MD08_C3_CANCEL_UNRESPONSIVE_WORKER_ALIVE") from exc

        drain.join(timeout=1.0)
        return ProcessRunResult(
            exit_code=exit_code if exit_code is not None else -9,
            timed_out=True,
            term_sent=term_sent,
            kill_sent=kill_sent,
            child_exited=True,
            process_group_exited=True,
            stdout=str(stdout_box.get("stdout", "")).strip(),
            status_code="HARD_TIMEOUT" if parent_signal is None else "PARENT_SIGNAL",
            parent_signal=parent_signal,
            stdout_truncated=bool(stdout_box.get("truncated")),
            pdeathsig_requested=True,
        )

    try:
        while True:
            if parent_signal is not None:
                timed_out = True
                return _escalate_and_reap()
            remaining = deadline - mono_clock()
            if remaining <= 0:
                timed_out = True
                break
            code = _wait(min(0.1, remaining))
            if code is not None:
                # Parent signal handler may have TERM'd the child concurrently —
                # prefer the parent-signal / escalate path when set.
                if parent_signal is not None:
                    timed_out = True
                    return _escalate_and_reap()
                if code == PDEATHSIG_SETUP_FAILED_EXIT and require_pdeathsig:
                    drain.join(timeout=1.0)
                    raise ProcessIsolationError("MD08_C3_PDEATHSIG_SETUP_FAILED")
                # Child exited — still confirm no descendants remain in the group.
                drain.join(timeout=2.0)
                # Give the kernel a moment to reparent/reap.
                sleeper(0.05)
                if _group_has_members():
                    # Descendants survived normal child exit — escalate.
                    return _escalate_and_reap()
                status = "OK" if code == 0 else "CHILD_NONZERO"
                return ProcessRunResult(
                    exit_code=code,
                    timed_out=False,
                    term_sent=False,
                    kill_sent=False,
                    child_exited=True,
                    process_group_exited=True,
                    stdout=str(stdout_box.get("stdout", "")).strip(),
                    status_code=status,
                    parent_signal=None,
                    stdout_truncated=bool(stdout_box.get("truncated")),
                    pdeathsig_requested=require_pdeathsig,
                )
        return _escalate_and_reap()
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)


def assert_flock_not_released_while_worker_alive(
    *,
    worker_alive: bool,
    flock_release_attempted: bool,
) -> None:
    """Safety assertion: forbid flock release mid-worker."""
    if worker_alive and flock_release_attempted:
        raise ProcessIsolationError("MD08_C3_FLOCK_RELEASE_WHILE_WORKER_ALIVE")


def python_module_argv(module: str, *args: str) -> list[str]:
    if not module or any(not isinstance(a, str) for a in args):
        raise ProcessIsolationError("MD08_C3_ARGV_INVALID")
    return [sys.executable, "-m", module, *args]


__all__ = (
    "C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD",
    "C3_MINIPC_CGROUP_PREFLIGHT_REQUIRED",
    "C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED",
    "DEFAULT_HARD_TIMEOUT_SECONDS",
    "DEFAULT_KILL_WAIT_SECONDS",
    "DEFAULT_TERM_GRACE_SECONDS",
    "MAX_HARD_TIMEOUT_SECONDS",
    "MAX_KILL_WAIT_SECONDS",
    "MAX_STDOUT_BYTES",
    "MAX_TERM_GRACE_SECONDS",
    "PDEATHSIG_SETUP_FAILED_EXIT",
    "POLICY_VERSION",
    "ProcessIsolationError",
    "ProcessRunResult",
    "assert_flock_not_released_while_worker_alive",
    "clamp_hard_timeout_seconds",
    "clamp_kill_wait_seconds",
    "clamp_term_grace_seconds",
    "python_module_argv",
    "run_with_hard_timeout",
)
