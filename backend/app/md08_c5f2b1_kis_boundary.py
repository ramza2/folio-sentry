"""F2-B1: offline KIS address policy and fixed-host TLS over a Unix socket.

No DNS lookup or TCP dial is performed here. This connection is not wired into
the live adapter, runtime, launcher or a production relay. A trusted supervisor
must provision the socket and enforce the complete lifecycle before activation.
"""
from __future__ import annotations

from http.client import HTTPSConnection
import ipaddress
import math
import os
from pathlib import Path
import socket
import ssl
import stat
import time

from app.md08_c5f2a_unix_relay import _directory_identity, _peer_uid, RelayError
from app.md08_https_adapter import KIS_HOSTNAME, KIS_PORT

MAX_DNS_RECORDS = 32
MAX_CONNECT_SECONDS = 5.0
# Explicit IPv4-only initial policy: no mapped IPv6 or transition addresses.
# Treat even one unsupported/unsafe answer as a failed resolution.
KIS_SOCKET_NAME = "kis.sock"


class KisBoundaryError(RuntimeError):
    """Fixed code only; never log endpoint details or payloads."""


def validate_kis_dns_answers(records: list[tuple]) -> tuple[str, ...]:
    """Validate complete getaddrinfo results for the fixed KIS endpoint.

    Caller must query only KIS_HOSTNAME/KIS_PORT, AF_INET/SOCK_STREAM/IPPROTO_TCP.
    This pure validator performs no resolution. Every returned entry is checked
    before a deduplicated tuple of canonical IPv4 strings is returned.
    """
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_DNS_RECORDS:
        raise KisBoundaryError("MD08_F2B_DNS_ANSWERS_INVALID")
    result = []
    for row in records:
        if not isinstance(row, tuple) or len(row) != 5:
            raise KisBoundaryError("MD08_F2B_DNS_ANSWERS_INVALID")
        family, kind, proto, canon, addr = row
        if (family != socket.AF_INET or kind != socket.SOCK_STREAM
                or proto != socket.IPPROTO_TCP or canon != ""
                or not isinstance(addr, tuple) or len(addr) != 2
                or type(addr[0]) is not str or type(addr[1]) is not int
                or addr[1] != KIS_PORT):
            raise KisBoundaryError("MD08_F2B_DNS_ANSWERS_INVALID")
        try:
            ip = ipaddress.IPv4Address(addr[0])
        except ValueError:
            raise KisBoundaryError("MD08_F2B_DNS_ANSWERS_INVALID") from None
        if (str(ip) != addr[0] or not ip.is_global or ip.is_private
                or ip.is_multicast or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_unspecified
                or ip in ipaddress.IPv4Network("192.0.0.0/24")):
            raise KisBoundaryError("MD08_F2B_DNS_ADDRESS_FORBIDDEN")
        if str(ip) not in result:
            result.append(str(ip))
    return tuple(result)


def _socket_identity(directory: Path, path: Path) -> tuple:
    try:
        directory_id = _directory_identity(directory)
        info = path.lstat()
    except (OSError, RelayError):
        raise KisBoundaryError("MD08_F2B_SOCKET_INVALID") from None
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise KisBoundaryError("MD08_F2B_SOCKET_INVALID")
    return directory_id, info.st_dev, info.st_ino


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if not math.isfinite(left) or left <= 0:
        raise KisBoundaryError("MD08_F2B_CONNECT_DEADLINE")
    return left


class KisUnixHTTPSConnection(HTTPSConnection):
    """Fixed KIS TLS identity with local AF_UNIX transport; offline tests only.

    Default trust store is mandatory for future production use. A caller-owned
    test CA context may be supplied only in isolated fixtures; verification
    and hostname checks must remain enabled. No direct IP/DNS fallback,
    CONNECT tunnel or caller-chosen TLS hostname. The host relay is responsible
    for the upstream destination policy; this class alone does not prove it.
    """

    def __init__(self, *, directory: Path, deadline: float,
                 context: ssl.SSLContext | None = None):
        if (type(deadline) not in (int, float) or not math.isfinite(deadline)
                or not 0 < deadline - time.monotonic() <= MAX_CONNECT_SECONDS):
            raise KisBoundaryError("MD08_F2B_CONNECT_DEADLINE")
        if not isinstance(directory, Path):
            raise KisBoundaryError("MD08_F2B_SOCKET_INVALID")
        self._directory = directory
        self._path = directory / KIS_SOCKET_NAME
        if len(os.fsencode(self._path)) >= 108:
            raise KisBoundaryError("MD08_F2B_SOCKET_INVALID")
        self._identity = _socket_identity(directory, self._path)
        self._absolute_deadline = deadline
        ctx = ssl.create_default_context() if context is None else context
        self._check_context(ctx)
        super().__init__(KIS_HOSTNAME, KIS_PORT, timeout=_remaining(deadline), context=ctx)
        self._attempted = False

    @staticmethod
    def _check_context(ctx: ssl.SSLContext) -> None:
        if (not isinstance(ctx, ssl.SSLContext) or not ctx.check_hostname
                or ctx.verify_mode != ssl.CERT_REQUIRED
                or ctx.protocol != ssl.PROTOCOL_TLS_CLIENT):
            raise KisBoundaryError("MD08_F2B_TLS_VERIFICATION_REQUIRED")

    def set_tunnel(self, *args, **kwargs):
        raise KisBoundaryError("MD08_F2B_TUNNEL_FORBIDDEN")

    def connect(self):
        if self._attempted:
            raise KisBoundaryError("MD08_F2B_RECONNECT_FORBIDDEN")
        self._attempted = True
        raw = tls = None
        try:
            if (self.host != KIS_HOSTNAME or self.port != KIS_PORT
                    or self._tunnel_host is not None):
                raise KisBoundaryError("MD08_F2B_ENDPOINT_INVALID")
            self._check_context(self._context)
            if _socket_identity(self._directory, self._path) != self._identity:
                raise KisBoundaryError("MD08_F2B_SOCKET_CHANGED")
            raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw.settimeout(_remaining(self._absolute_deadline))
            raw.connect(str(self._path))
            if (_peer_uid(raw) != os.geteuid()
                    or _socket_identity(self._directory, self._path) != self._identity):
                raise KisBoundaryError("MD08_F2B_PEER_OR_SOCKET_CHANGED")
            raw.settimeout(_remaining(self._absolute_deadline))
            tls = self._context.wrap_socket(raw, server_hostname=KIS_HOSTNAME,
                                            do_handshake_on_connect=False)
            tls.settimeout(_remaining(self._absolute_deadline))
            tls.do_handshake()
            tls.settimeout(_remaining(self._absolute_deadline))
            self.sock = tls
            tls = raw = None
        except KisBoundaryError:
            raise
        except ssl.SSLCertVerificationError:
            raise KisBoundaryError("MD08_F2B_TLS_CERTIFICATE_REJECTED") from None
        except (TimeoutError, socket.timeout):
            raise KisBoundaryError("MD08_F2B_CONNECT_DEADLINE") from None
        except (OSError, RelayError, ValueError):
            raise KisBoundaryError("MD08_F2B_CONNECT_FAILED") from None
        finally:
            if tls is not None:
                tls.close()
            if raw is not None:
                raw.close()
