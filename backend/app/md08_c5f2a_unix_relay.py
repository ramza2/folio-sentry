"""MD08C5-F2-A: bounded Unix stream relay primitive (synthetic only).

No listener is opened on import. No DNS, TCP dialing, live KIS/DB integration
or daemon entrypoint. The future supervisor owns the absolute deadline and
supplies a trusted, bounded upstream factory. For this phase only a connected
AF_UNIX stream may be returned. Do not expose the factory to client data.
"""
from __future__ import annotations

from dataclasses import dataclass
import errno
import math
import os
from pathlib import Path
import select
import socket
import stat
import struct
import threading
import time
from typing import Callable

SOCKET_NAMES = frozenset({"kis.sock", ".s.PGSQL.5432"})
CHUNK_BYTES = 16 * 1024
MAX_RELAY_SECONDS = 119.0


class RelayError(RuntimeError):
    """Fixed error code only; do not include payloads or upstream errors."""


@dataclass(frozen=True, slots=True)
class RelayLimits:
    max_connections: int = 4
    max_bytes: int = 8 * 1024 * 1024
    idle_seconds: float = 5.0

    def __post_init__(self):
        if (type(self.max_connections) is not int or not 1 <= self.max_connections <= 16
                or type(self.max_bytes) is not int or not 1 <= self.max_bytes <= 16 * 1024 * 1024
                or type(self.idle_seconds) not in (int, float)
                or not math.isfinite(self.idle_seconds) or not 0 < self.idle_seconds <= 10):
            raise RelayError("MD08_F2A_LIMITS_INVALID")


@dataclass(frozen=True, slots=True)
class RelayResult:
    client_bytes: int
    upstream_bytes: int


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if not math.isfinite(left) or left <= 0:
        raise RelayError("MD08_F2A_DEADLINE")
    return left


def _directory_identity(path: Path) -> tuple[int, int]:
    try:
        if (not isinstance(path, Path) or not path.is_absolute()
                or path.resolve(strict=True) != path):
            raise RelayError("MD08_F2A_DIRECTORY_INVALID")
        info = path.lstat()
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, RelayError):
            raise
        raise RelayError("MD08_F2A_DIRECTORY_INVALID") from None
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise RelayError("MD08_F2A_DIRECTORY_INVALID")
    return info.st_dev, info.st_ino


def _peer_uid(conn: socket.socket) -> int:
    if not hasattr(socket, "SO_PEERCRED"):
        raise RelayError("MD08_F2A_PEER_CREDENTIALS_UNAVAILABLE")
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _, uid, _ = struct.unpack("3i", raw)
    except (OSError, struct.error):
        raise RelayError("MD08_F2A_PEER_CREDENTIALS_UNAVAILABLE") from None
    return uid


def _stream_error(phase: str, exc: OSError) -> RelayError:
    # Preserve existing public error contract. Internal diagnostics carry
    # only a fixed stage and numeric errno, never data or exception text.
    error = RelayError("MD08_F2A_STREAM_FAILED")
    error.phase = phase
    error.socket_errno = exc.errno if type(exc.errno) is int else None
    return error


def _shutdown_write(conn: socket.socket, *, buffers_empty: bool) -> None:
    """Propagate FIN, allowing only a provably completed TCP terminal EOF.

    Linux can return ENOTCONN when both TCP directions have already ended.
    This is not permission to ignore reset, EPIPE, pending bytes or a live
    peer. The call site has already observed the opposite direction's EOF.
    """
    try:
        conn.shutdown(socket.SHUT_WR)
    except OSError as exc:
        if (exc.errno == errno.ENOTCONN and conn.family == socket.AF_INET
                and buffers_empty):
            try:
                if (conn.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
                        and conn.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""):
                    return
            except OSError as probe:
                raise _stream_error("shutdown_probe", probe) from None
        raise _stream_error("shutdown", exc) from None


def _pump(client: socket.socket, upstream: socket.socket, *, deadline: float,
          limits: RelayLimits, remaining_bytes: int) -> RelayResult:
    """Two bounded buffers; propagate half-close only after queued bytes drain."""
    sockets = (client, upstream)
    buffers = [bytearray(), bytearray()]  # bytes read from each source
    eof = [False, False]
    shut = [False, False]
    counts = [0, 0]
    idle_deadline = time.monotonic() + limits.idle_seconds
    for conn in sockets:
        conn.setblocking(False)

    def annotate(error: RelayError, side: int | None) -> RelayError:
        # Diagnostic metadata only; no payload, addresses, TLS keys or SQL.
        error.stream_side = ("client", "upstream")[side] if side is not None else "both"
        error.stream_eof = tuple(eof)
        error.stream_fin = tuple(shut)
        error.stream_pending = tuple(len(buf) for buf in buffers)
        error.stream_bytes = tuple(counts)
        return error

    while True:
        _remaining(deadline)
        for i in range(2):
            if eof[i] and not buffers[i] and not shut[i]:
                try:
                    _shutdown_write(sockets[1-i], buffers_empty=not any(buffers))
                except RelayError as exc:
                    raise annotate(exc, 1-i) from None
                shut[i] = True
        if all(shut):
            return RelayResult(*counts)
        idle_left = idle_deadline - time.monotonic()
        if idle_left <= 0:
            raise RelayError("MD08_F2A_IDLE_TIMEOUT")
        reads = [sockets[i] for i in range(2) if not eof[i] and not buffers[i]]
        writes = [sockets[1-i] for i in range(2) if buffers[i]]
        try:
            readable, writable, _ = select.select(
                reads, writes, [], min(_remaining(deadline), idle_left),
            )
        except OSError as exc:
            raise annotate(_stream_error("select", exc), None) from None
        for i in range(2):
            _remaining(deadline)
            if sockets[i] in readable:
                try:
                    data = sockets[i].recv(min(CHUNK_BYTES, remaining_bytes - sum(counts) + 1))
                except BlockingIOError:
                    continue
                except OSError as exc:
                    raise annotate(_stream_error("recv", exc), i) from None
                if not data:
                    eof[i] = True
                else:
                    counts[i] += len(data)
                    if sum(counts) > remaining_bytes:
                        raise RelayError("MD08_F2A_BYTE_LIMIT")
                    buffers[i].extend(data)
                    idle_deadline = time.monotonic() + limits.idle_seconds
            if sockets[1-i] in writable and buffers[i]:
                try:
                    sent = sockets[1-i].send(buffers[i])
                except BlockingIOError:
                    continue
                except OSError as exc:
                    raise annotate(_stream_error("send", exc), 1-i) from None
                if sent <= 0:
                    raise RelayError("MD08_F2A_STREAM_FAILED")
                del buffers[i][:sent]
                idle_deadline = time.monotonic() + limits.idle_seconds


class SyntheticUnixRelay:
    """One listener, sequential connections, aggregate byte/connection limits.

    Use with a private, pre-provisioned directory. No stale-path unlink.
    SO_PEERCRED restricts peers to the relay's effective UID on Linux.
    A stream fault poisons the listener; the owner must close it, not retry.
    The supplied factory gets only the remaining absolute deadline, never
    bytes or a destination from the client. It must be bounded independently.
    """

    def __init__(self, *, directory: Path, name: str, deadline: float,
                 limits: RelayLimits = RelayLimits()):
        if name not in SOCKET_NAMES:
            raise RelayError("MD08_F2A_SOCKET_NAME_INVALID")
        if (type(deadline) not in (int, float) or not math.isfinite(deadline)
                or not 0 < deadline - time.monotonic() <= MAX_RELAY_SECONDS):
            raise RelayError("MD08_F2A_DEADLINE_INVALID")
        self._directory_id = _directory_identity(directory)
        self.path = directory / name
        if len(os.fsencode(self.path)) >= 108:
            raise RelayError("MD08_F2A_SOCKET_PATH_TOO_LONG")
        self._deadline = deadline
        self._limits = limits
        self._listener: socket.socket | None = None
        self._socket_id: tuple[int, int] | None = None
        self._attempts = 0
        self._bytes = 0
        self._failed = False
        self._used = False
        self._serving = threading.Lock()

    def _check_directory(self) -> None:
        if _directory_identity(self.path.parent) != self._directory_id:
            raise RelayError("MD08_F2A_DIRECTORY_CHANGED")

    def _check_path(self, *, require_mode=True) -> None:
        self._check_directory()
        try:
            info = self.path.lstat()
        except OSError:
            raise RelayError("MD08_F2A_SOCKET_IDENTITY_CHANGED") from None
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or (info.st_dev, info.st_ino) != self._socket_id
                or (require_mode and stat.S_IMODE(info.st_mode) != 0o600)):
            raise RelayError("MD08_F2A_SOCKET_IDENTITY_CHANGED")

    def __enter__(self):
        if self._used:
            raise RelayError("MD08_F2A_REUSE_FORBIDDEN")
        self._used = True
        _remaining(self._deadline)
        self._check_directory()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener = listener
        try:
            # bind fails if ANY existing socket, file or symlink is present.
            listener.bind(str(self.path))
            info = self.path.lstat()
            self._socket_id = (info.st_dev, info.st_ino)
            self._check_path(require_mode=False)
            self.path.chmod(0o600)
            self._check_path()
            listener.listen(1)
            return self
        except (OSError, RelayError) as exc:
            self.close()
            if isinstance(exc, RelayError):
                raise
            raise RelayError("MD08_F2A_BIND_FAILED") from None

    def serve_one(self, upstream_factory: Callable[[float], socket.socket]) -> RelayResult:
        if not self._serving.acquire(blocking=False):
            raise RelayError("MD08_F2A_CONCURRENT_SERVE_FORBIDDEN")
        try:
            return self._serve_one(upstream_factory)
        finally:
            self._serving.release()

    def _serve_one(self, upstream_factory: Callable[[float], socket.socket]) -> RelayResult:
        if self._failed or self._listener is None:
            raise RelayError("MD08_F2A_RELAY_UNAVAILABLE")
        if self._attempts >= self._limits.max_connections:
            raise RelayError("MD08_F2A_CONNECTION_LIMIT")
        if self._bytes >= self._limits.max_bytes:
            raise RelayError("MD08_F2A_BYTE_LIMIT")
        client = upstream = None
        try:
            self._check_path()
            self._listener.settimeout(_remaining(self._deadline))
            client, _ = self._listener.accept()
            self._attempts += 1
            self._check_path()
            _remaining(self._deadline)
            if _peer_uid(client) != os.geteuid():
                raise RelayError("MD08_F2A_PEER_UID_MISMATCH")
            upstream = upstream_factory(self._deadline)
            self._validate_upstream(upstream)
            _remaining(self._deadline)
            result = _pump(client, upstream, deadline=self._deadline,
                           limits=self._limits, remaining_bytes=self._limits.max_bytes - self._bytes)
            self._bytes += result.client_bytes + result.upstream_bytes
            return result
        except RelayError:
            self._failed = True
            raise
        except socket.timeout:
            self._failed = True
            raise RelayError("MD08_F2A_DEADLINE") from None
        except Exception:
            self._failed = True
            raise RelayError("MD08_F2A_STREAM_FAILED") from None
        finally:
            if client is not None:
                client.close()
            if isinstance(upstream, socket.socket):
                upstream.close()

    def _validate_upstream(self, upstream: socket.socket) -> None:
        # Default path remains strictly synthetic; dedicated subclasses must
        # independently enforce a fixed destination before pumping any bytes.
        if (not isinstance(upstream, socket.socket)
                or upstream.family != socket.AF_UNIX
                or upstream.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM):
            raise RelayError("MD08_F2A_SYNTHETIC_UPSTREAM_REQUIRED")
        upstream.getpeername()

    def close(self) -> None:
        if not self._serving.acquire(blocking=False):
            raise RelayError("MD08_F2A_CLOSE_WHILE_SERVING")
        try:
            self._close()
        finally:
            self._serving.release()

    def _close(self) -> None:
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        if self._socket_id is not None:
            self._check_path(require_mode=False)
            self.path.unlink()
            self._socket_id = None

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
