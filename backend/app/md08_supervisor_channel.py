"""MD08C3: supervisor→worker authentication via inherited private FD.

Env token length alone is **not** authentication. The supervisor seals a permit
into an anonymous pipe and passes the read end to the child with ``pass_fds``.
Workers must adopt the permit from that FD. Hand-built permits and arbitrary
env tokens are rejected.
"""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
import json
import os
import stat
import struct
from typing import Literal

POLICY_VERSION = "MD08C3_SUPERVISOR_CHANNEL_V1"
ENV_SUPERVISOR_FD = "FOLIOSENTRY_MD08_C3_SUPERVISOR_FD"
# Legacy env token may still be set for diagnostics but NEVER authenticates alone.
ENV_SUPERVISOR_PERMIT_TOKEN = "FOLIOSENTRY_MD08_C3_SUPERVISOR_PERMIT"
_MAX_PAYLOAD = 4096


class SupervisorChannelError(RuntimeError):
    """Fixed error code only."""


@dataclass(frozen=True, slots=True)
class SupervisorPermit:
    """Permit value. ``fd_adopted`` is True only after reading a sealed pipe FD."""

    token: str
    approval_id: str
    allow_synthetic: bool = False
    fd_adopted: bool = False


@dataclass(frozen=True, slots=True)
class SealedSupervisorChannel:
    """Parent-held sealed channel: child inherits ``read_fd`` only."""

    read_fd: int
    permit: SupervisorPermit
    schema: Literal["MD08C3_SUPERVISOR_CHANNEL_V1"] = "MD08C3_SUPERVISOR_CHANNEL_V1"


def _payload_for(permit: SupervisorPermit) -> bytes:
    body = {
        "schema": POLICY_VERSION,
        "token": permit.token,
        "approval_id": permit.approval_id,
        "allow_synthetic": bool(permit.allow_synthetic),
    }
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(raw) > _MAX_PAYLOAD:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PAYLOAD_TOO_LARGE")
    return struct.pack("!I", len(raw)) + raw


def seal_supervisor_permit(permit: SupervisorPermit) -> SealedSupervisorChannel:
    """Write permit to a pipe; return child read FD (CLOEXEC cleared for pass_fds)."""
    if not isinstance(permit, SupervisorPermit):
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PERMIT_INVALID")
    if permit.fd_adopted:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PERMIT_ALREADY_ADOPTED")
    if not permit.token or len(permit.token) < 32:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PERMIT_INVALID")
    if not permit.approval_id:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PERMIT_INVALID")

    r_fd, w_fd = os.pipe()
    try:
        # Child keeps read end across exec via pass_fds (must not be CLOEXEC).
        flags_r = fcntl.fcntl(r_fd, fcntl.F_GETFD)
        fcntl.fcntl(r_fd, fcntl.F_SETFD, flags_r & ~fcntl.FD_CLOEXEC)
        flags_w = fcntl.fcntl(w_fd, fcntl.F_GETFD)
        fcntl.fcntl(w_fd, fcntl.F_SETFD, flags_w | fcntl.FD_CLOEXEC)
        payload = _payload_for(permit)
        os.write(w_fd, payload)
    except OSError as exc:
        for fd in (r_fd, w_fd):
            try:
                os.close(fd)
            except OSError:
                pass
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_SEAL_FAILED") from exc
    finally:
        try:
            os.close(w_fd)
        except OSError:
            pass
    return SealedSupervisorChannel(read_fd=r_fd, permit=permit)


def _read_exact(fd: int, n: int) -> bytes:
    chunks: list[bytes] = []
    got = 0
    while got < n:
        piece = os.read(fd, n - got)
        if not piece:
            raise SupervisorChannelError("MD08_C3_SUPERVISOR_FD_EOF")
        chunks.append(piece)
        got += len(piece)
    return b"".join(chunks)


def adopt_supervisor_permit_from_fd(
    *,
    approval_id: str,
    fd: int | None = None,
) -> SupervisorPermit:
    """Child: adopt permit from inherited pipe FD. Env token alone is rejected."""
    if fd is None:
        raw = os.environ.get(ENV_SUPERVISOR_FD, "").strip()
        if not raw.isdigit():
            raise SupervisorChannelError("MD08_C3_SUPERVISOR_FD_REQUIRED")
        fd = int(raw)
    if type(fd) is not int or fd < 0:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_FD_INVALID")
    try:
        info = os.fstat(fd)
    except OSError as exc:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_FD_INVALID") from exc
    if not stat.S_ISFIFO(info.st_mode):
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_FD_NOT_PIPE")

    try:
        header = _read_exact(fd, 4)
        (length,) = struct.unpack("!I", header)
        if length < 1 or length > _MAX_PAYLOAD:
            raise SupervisorChannelError("MD08_C3_SUPERVISOR_PAYLOAD_INVALID")
        raw = _read_exact(fd, length)
    except SupervisorChannelError:
        raise
    except OSError as exc:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_FD_READ_FAILED") from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PAYLOAD_INVALID") from exc
    if not isinstance(data, dict) or data.get("schema") != POLICY_VERSION:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PAYLOAD_INVALID")
    token = data.get("token")
    aid = data.get("approval_id")
    synthetic = data.get("allow_synthetic")
    if not isinstance(token, str) or len(token) < 32:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PERMIT_INVALID")
    if not isinstance(aid, str) or aid != approval_id:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_APPROVAL_MISMATCH")
    if type(synthetic) is not bool:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PAYLOAD_INVALID")
    return SupervisorPermit(
        token=token,
        approval_id=aid,
        allow_synthetic=synthetic,
        fd_adopted=True,
    )


def require_fd_adopted_permit(
    permit: SupervisorPermit | None,
    *,
    approval_id: str,
) -> SupervisorPermit:
    """Accept only FD-adopted permits. Bare objects / env tokens fail closed."""
    if permit is None:
        return adopt_supervisor_permit_from_fd(approval_id=approval_id)
    if not isinstance(permit, SupervisorPermit):
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PERMIT_INVALID")
    if not permit.fd_adopted:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PERMIT_NOT_ADOPTED")
    if permit.approval_id != approval_id:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_APPROVAL_MISMATCH")
    if not permit.token or len(permit.token) < 32:
        raise SupervisorChannelError("MD08_C3_SUPERVISOR_PERMIT_INVALID")
    return permit


__all__ = (
    "ENV_SUPERVISOR_FD",
    "ENV_SUPERVISOR_PERMIT_TOKEN",
    "POLICY_VERSION",
    "SealedSupervisorChannel",
    "SupervisorChannelError",
    "SupervisorPermit",
    "adopt_supervisor_permit_from_fd",
    "require_fd_adopted_permit",
    "seal_supervisor_permit",
)
