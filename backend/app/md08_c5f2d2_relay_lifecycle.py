"""F2-D2: supervised, strictly synthetic relay children.

No live resolver, TCP dial, DB, secret or Docker access. The parent owns a
durable registry and deadline; this module never clears that registry.
Two fixed children use AF_UNIX only, with fixed synthetic responses.
"""
from __future__ import annotations

import ctypes
import math
import os
from pathlib import Path
import select
import signal
import socket
import stat
import subprocess
import sys
import threading
import time

from app.md08_c5f2a_unix_relay import (
    RelayError, RelayLimits, SyntheticUnixRelay, _directory_identity, _peer_uid,
)

NAMES = ("kis.sock", ".s.PGSQL.5432")
MOUNT_TARGET = "/run/md08-relays"
ENV_SYNTHETIC_RELAY_PROBE = "FOLIOSENTRY_MD08_F2D2_SYNTHETIC_RELAY_PROBE"
PROBE_MARKER = "MD08C4B_STATUS=F2D2_SYNTHETIC_RELAY_PROBE_PASS"
REQUEST = b"MD08_SYNTHETIC_PROBE"
RESPONSE = b"MD08_SYNTHETIC_OK"
MODULE = "app.md08_c5f2d2_relay_lifecycle"
MAX_SECONDS = 119.0


def _remaining(deadline):
    left = deadline - time.monotonic()
    if not math.isfinite(left) or left <= 0:
        raise RelayError("MD08_F2D2_DEADLINE")
    return left


def _identity(path):
    info = path.lstat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise RelayError("MD08_F2D2_SOCKET_INVALID")
    return info.st_dev, info.st_ino


def _arm_parent_death(parent):
    # In the child after exec; the expected PID also detects death before
    # prctl. No preexec_fn in the potentially threaded launcher.
    if os.getppid() != parent or ctypes.CDLL(None, use_errno=True).prctl(
            1, int(signal.SIGKILL), 0, 0, 0) != 0 or os.getppid() != parent:
        raise RelayError("MD08_F2D2_PARENT_GONE")


def _child(directory, name, deadline, parent, ready_fd):
    _arm_parent_death(parent)
    os.umask(0o077)
    limits = RelayLimits(max_connections=1, max_bytes=1024, idle_seconds=3)
    with SyntheticUnixRelay(directory=directory, name=name, deadline=deadline,
                            limits=limits) as relay:
        os.write(ready_fd, b"R")
        os.close(ready_fd)

        def factory(until):
            left, right = socket.socketpair()
            def fixture():
                with right:
                    right.settimeout(min(3, _remaining(until)))
                    data = bytearray()
                    try:
                        while True:
                            chunk = right.recv(128)
                            if not chunk:
                                break
                            data.extend(chunk)
                            if len(data) > len(REQUEST):
                                return
                        if data == REQUEST:
                            right.sendall(RESPONSE)
                            right.shutdown(socket.SHUT_WR)
                    except OSError:
                        return
            threading.Thread(target=fixture, daemon=True).start()
            return left

        relay.serve_one(factory)
        # Stay alive until the owner requests teardown. An exhausted
        # fixture is not restarted and never accepts another connection.
        while True:
            time.sleep(min(0.1, _remaining(deadline)))


def probe_synthetic_relays(directory: Path, *, deadline: float) -> None:
    """Fixed synthetic request, no TLS, DB protocol or credentials."""
    directory_id = _directory_identity(directory)
    if set(p.name for p in directory.iterdir()) != set(NAMES):
        raise RelayError("MD08_F2D2_DIRECTORY_CHANGED")
    for name in NAMES:
        path = directory / name
        pinned = _identity(path)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(min(3, _remaining(deadline)))
            conn.connect(str(path))
            if (_peer_uid(conn) != os.geteuid() or _identity(path) != pinned
                    or _directory_identity(directory) != directory_id):
                raise RelayError("MD08_F2D2_CHILD_OR_SOCKET_CHANGED")
            conn.settimeout(min(3, _remaining(deadline)))
            conn.sendall(REQUEST)
            conn.shutdown(socket.SHUT_WR)
            data = bytearray()
            while True:
                conn.settimeout(min(3, _remaining(deadline)))
                part = conn.recv(len(RESPONSE) + 1 - len(data))
                if not part:
                    break
                data.extend(part)
                if len(data) > len(RESPONSE):
                    raise RelayError("MD08_F2D2_PROBE_FAILED")
            if data != RESPONSE:
                raise RelayError("MD08_F2D2_PROBE_FAILED")
            _remaining(deadline)


class RelayChildren:
    """Two direct children, no descendants beyond in-process fixture threads.

    A fresh private directory is provisioned by the caller after durable
    pending. Child identities are held as Popen handles (never PID lookup
    from a journal). Failed readiness or uncertain cleanup poisons the run.
    """
    def __init__(self, directory: Path, *, deadline: float):
        if (type(deadline) not in (int, float)
                or not 0 < _remaining(deadline) <= MAX_SECONDS):
            raise RelayError("MD08_F2D2_DEADLINE")
        self.directory = directory
        self.deadline = deadline
        self.directory_id = _directory_identity(directory)
        if any(directory.iterdir()):
            raise RelayError("MD08_F2D2_DIRECTORY_NOT_EMPTY")
        if any(len(os.fsencode(directory / name)) >= 108 for name in NAMES):
            raise RelayError("MD08_F2D2_SOCKET_PATH_TOO_LONG")
        self.children = {}
        self.identities = {}
        self.used = False

    def _check_directory(self):
        if _directory_identity(self.directory) != self.directory_id:
            raise RelayError("MD08_F2D2_DIRECTORY_CHANGED")

    def start(self):
        if self.used:
            raise RelayError("MD08_F2D2_REUSE")
        self.used = True
        self._check_directory()
        for name in NAMES:
            _remaining(self.deadline)
            read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
            try:
                try:
                    proc = subprocess.Popen(
                        [sys.executable, "-m", MODULE, str(self.directory), name,
                         repr(self.deadline), str(os.getpid()), str(write_fd)],
                        cwd=str(Path(__file__).resolve().parents[1]),
                        env={"PATH": "/usr/bin:/bin", "LANG": "C",
                             "PYTHONDONTWRITEBYTECODE": "1"},
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, close_fds=True,
                        pass_fds=(write_fd,), start_new_session=True,
                    )
                    self.children[name] = proc
                finally:
                    os.close(write_fd)
                readable, _, _ = select.select(
                    [read_fd], [], [], min(5, _remaining(self.deadline)))
                if not readable or os.read(read_fd, 1) != b"R":
                    raise RelayError("MD08_F2D2_READY_FAILED")
                self.identities[name] = _identity(self.directory / name)
                _remaining(self.deadline)
            finally:
                os.close(read_fd)
        self.assert_ready()

    def assert_ready(self):
        _remaining(self.deadline)
        self._check_directory()
        if set(self.children) != set(NAMES) or set(self.identities) != set(NAMES):
            raise RelayError("MD08_F2D2_READY_FAILED")
        for name, proc in self.children.items():
            if proc.poll() is not None or _identity(self.directory / name) != self.identities[name]:
                raise RelayError("MD08_F2D2_CHILD_OR_SOCKET_CHANGED")
        if set(p.name for p in self.directory.iterdir()) != set(NAMES):
            raise RelayError("MD08_F2D2_DIRECTORY_CHANGED")

    def close(self, *, deadline: float) -> bool:
        # Only signal our own direct, unreaped child. Fixed fixture code
        # cannot spawn subprocesses. Do not signal recycled PID/group IDs.
        clean = True
        for proc in self.children.values():
            try:
                if proc.poll() is None:
                    proc.terminate()
            except OSError:
                clean = False
        for proc in self.children.values():
            try:
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=min(1, _remaining(deadline)))
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=min(2, _remaining(deadline)))
                if proc.poll() is None:
                    clean = False
            except (OSError, RelayError, subprocess.TimeoutExpired):
                # Even if the wait budget expired, attempt to stop our own
                # still-live child; do not claim verified reap/cleanup.
                clean = False
                try:
                    if proc.poll() is None:
                        proc.kill()
                except OSError:
                    pass
        if not clean:
            return False
        try:
            _remaining(deadline)
            self._check_directory()
            for path in self.directory.iterdir():
                # Never unlink a socket that was not positively identified
                # at readiness. Failed startup can therefore retain pending.
                if path.name not in self.identities or _identity(path) != self.identities[path.name]:
                    return False
                path.unlink()
            return not any(self.directory.iterdir()) and _remaining(deadline) > 0
        except (OSError, RelayError):
            return False


if __name__ == "__main__":
    try:
        if len(sys.argv) != 6 or sys.argv[2] not in NAMES:
            raise RelayError("MD08_F2D2_CHILD_ARGS_INVALID")
        _child(Path(sys.argv[1]), sys.argv[2], float(sys.argv[3]),
               int(sys.argv[4]), int(sys.argv[5]))
    except (OSError, ValueError, RelayError):
        raise SystemExit(1) from None
