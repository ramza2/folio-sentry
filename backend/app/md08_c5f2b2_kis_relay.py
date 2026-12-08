"""F2-B2: fixed-destination KIS relay primitives; live execution hard blocked.

No imports or constructors resolve DNS, dial TCP or start a process. A future
approved supervisor must provide the absolute run deadline and own cleanup.
The existing synthetic relay still rejects all TCP upstreams.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Literal

from app.md08_c5f2a_unix_relay import RelayError, RelayLimits, RelayResult, SyntheticUnixRelay
from app.md08_c5f2b1_kis_boundary import (
    KisBoundaryError, MAX_CONNECT_SECONDS, MAX_DNS_RECORDS, validate_kis_dns_answers,
)
from app.md08_https_adapter import KIS_HOSTNAME, KIS_PORT, MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED

MD08_F2B2_LIVE_RELAY_ACTIVATED: Literal[False] = False
MAX_RESOLVER_BYTES = 8192
# Fixed child code, no client data, user arguments, shell, or credentials.
# Query one fixed endpoint and return only a bounded JSON getaddrinfo result.
_RESOLVER_SOURCE = """
import json, socket
rows = socket.getaddrinfo("openapi.koreainvestment.com", 9443, socket.AF_INET,
                          socket.SOCK_STREAM, socket.IPPROTO_TCP, 0)
if not 1 <= len(rows) <= 32:
    raise SystemExit(2)
raw = json.dumps(rows, separators=(",", ":"))
if len(raw.encode("utf-8")) > 8192:
    raise SystemExit(2)
print(raw)
"""


def _require_live_gate() -> None:
    if (MD08_F2B2_LIVE_RELAY_ACTIVATED is not True
            or MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is not True):
        raise RelayError("MD08_F2B2_LIVE_RELAY_BLOCKED")
    if (KIS_HOSTNAME, KIS_PORT) != ("openapi.koreainvestment.com", 9443):
        raise RelayError("MD08_F2B2_ENDPOINT_INVALID")


def _remaining(deadline: float) -> float:
    if type(deadline) not in (int, float):
        raise RelayError("MD08_F2B2_CONNECT_DEADLINE")
    left = deadline - time.monotonic()
    if not math.isfinite(left) or left <= 0:
        raise RelayError("MD08_F2B2_CONNECT_DEADLINE")
    return left


def _run_resolver_process(source: str, *, deadline: float) -> bytes:
    """Run trusted fixed Python code; timeout kills and reaps the direct child.

    Private test seam: only module constant in live path. The fixed child
    bounds its own output and creates no other processes. subprocess creation/
    OS stalls are not independently hard-killed by this helper.
    """
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", source],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "LANG": "C"}, cwd="/",
            close_fds=True, timeout=_remaining(deadline), check=False,
        )
    except subprocess.TimeoutExpired:
        raise RelayError("MD08_F2B2_DNS_TIMEOUT") from None
    except OSError:
        raise RelayError("MD08_F2B2_DNS_FAILED") from None
    _remaining(deadline)
    if proc.returncode != 0 or not 0 < len(proc.stdout) <= MAX_RESOLVER_BYTES:
        raise RelayError("MD08_F2B2_DNS_FAILED")
    return proc.stdout


def _parse_resolver_output(raw: bytes) -> tuple[str, ...]:
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_RESOLVER_BYTES:
        raise RelayError("MD08_F2B2_DNS_INVALID")
    try:
        rows = json.loads(raw)
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_DNS_RECORDS:
            raise ValueError
        normalized = []
        for row in rows:
            if (not isinstance(row, list) or len(row) != 5
                    or any(type(x) is not int for x in row[:3])
                    or not isinstance(row[4], list)):
                raise ValueError
            normalized.append((*row[:4], tuple(row[4])))
        return validate_kis_dns_answers(normalized)
    except (ValueError, UnicodeError, KisBoundaryError, RecursionError):
        raise RelayError("MD08_F2B2_DNS_INVALID") from None


def _resolve_kis(deadline: float) -> tuple[str, ...]:
    _require_live_gate()
    return _parse_resolver_output(_run_resolver_process(_RESOLVER_SOURCE, deadline=deadline))


def _dial_kis(ip: str, deadline: float) -> socket.socket:
    """Validate again and connect once to a canonical numeric IPv4 + fixed port."""
    _require_live_gate()
    try:
        pinned = validate_kis_dns_answers([
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, KIS_PORT)),
        ])[0]
    except KisBoundaryError:
        raise RelayError("MD08_F2B2_DNS_INVALID") from None
    conn = None
    try:
        _remaining(deadline)
        conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        conn.settimeout(_remaining(deadline))
        # Numeric canonical IPv4: no hostname re-resolution and no fallback.
        conn.connect((pinned, KIS_PORT))
        _remaining(deadline)
        if conn.getpeername() != (pinned, KIS_PORT):
            raise RelayError("MD08_F2B2_UPSTREAM_IDENTITY_MISMATCH")
        result, conn = conn, None
        return result
    except RelayError:
        raise
    except TimeoutError:
        raise RelayError("MD08_F2B2_CONNECT_DEADLINE") from None
    except OSError:
        raise RelayError("MD08_F2B2_CONNECT_FAILED") from None
    finally:
        if conn is not None:
            conn.close()


class KisFixedRelay(SyntheticUnixRelay):
    """Fixed KIS socket, no caller-supplied destination or upstream factory.

    Live gate is checked before binding, accepting, resolving or dialing.
    TLS is end-to-end in the client; relay pumps opaque encrypted bytes.
    """

    def __init__(self, *, directory: Path, deadline: float,
                 limits: RelayLimits = RelayLimits()):
        super().__init__(directory=directory, name="kis.sock", deadline=deadline, limits=limits)
        self._selected_ip: str | None = None

    def __enter__(self):
        _require_live_gate()
        return super().__enter__()

    def serve_one(self) -> RelayResult:
        _require_live_gate()
        return super().serve_one(self._open_upstream)

    def _open_upstream(self, deadline: float) -> socket.socket:
        _require_live_gate()
        connect_deadline = min(deadline, time.monotonic() + MAX_CONNECT_SECONDS)
        _remaining(connect_deadline)
        # Validate ALL DNS results, then select exactly one. No retry on failure.
        addresses = _resolve_kis(connect_deadline)
        self._selected_ip = addresses[0]
        _remaining(connect_deadline)
        return _dial_kis(self._selected_ip, connect_deadline)

    def _validate_upstream(self, upstream: socket.socket) -> None:
        _require_live_gate()
        if (not isinstance(upstream, socket.socket) or upstream.family != socket.AF_INET
                or upstream.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
                or self._selected_ip is None
                or upstream.getpeername() != (self._selected_ip, KIS_PORT)):
            raise RelayError("MD08_F2B2_UPSTREAM_IDENTITY_MISMATCH")
