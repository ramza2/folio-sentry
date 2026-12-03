"""MD08C3: real KIS HTTPS adapter with phase + overall deadlines (default blocked).

Fixed production hostname, daily/token path allowlist, RAW/pilot binding only,
no redirects, response size limit. Connect/response/body budgets AND overall
deadline are enforced. Cancel closes the owned connection so workers exit.

Outbound calls still require separate owner ops authorization; this module
never issues live traffic by import alone. No OHLCV/token/body logging.
"""
from __future__ import annotations

from dataclasses import dataclass
from http.client import HTTPSConnection, HTTPResponse
import json
import socket
import ssl
import threading
import time
from typing import Callable, Literal, Mapping
from urllib.parse import urlencode

from app.kis_readonly import (
    ALLOWED_CALLS,
    KR_DAILY_PATH,
    KIS_BASE,
    MAX_RESPONSE_BYTES,
    TOKEN_PATH,
    US_DAILY_PATH,
)
from app.md08_execution_safety import bind_raw_daily_request
from app.md08_long_history_planner import CalendarWindow
from app.md08_progress_store import instrument_key

POLICY_VERSION = "MD08C3_HTTPS_ADAPTER_V3"
KIS_HOSTNAME = "openapi.koreainvestment.com"
KIS_PORT = 9443
# Long-history allowlist: token + KR/US daily only (no current-price paths).
MD08_ALLOWED_CALLS = frozenset({
    ("POST", TOKEN_PATH),
    ("GET", KR_DAILY_PATH),
    ("GET", US_DAILY_PATH),
})
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_RESPONSE_TIMEOUT_SECONDS = 10.0
DEFAULT_BODY_TIMEOUT_SECONDS = 10.0
DEFAULT_OVERALL_TIMEOUT_SECONDS = 15.0
# Absolute phase *budgets* are applied via socket settimeout + monotonic
# remaining checks. This is NOT a proven kernel-level mid-read hard cut
# independent of the socket stack — do not claim phase hard-timeout PASS.
PHASE_BUDGETS_APPLIED: Literal[True] = True
PHASE_KERNEL_HARD_CUT_VERIFIED: Literal[False] = False
PHASE_TIMEOUTS_ENFORCED: Literal[True] = True  # budgets + overall deadline checks
# This PR is offline runtime only. Real MD08→KIS HTTPS cannot be unlocked by
# env / permit / outbound_enabled alone. Flip only in a separate activation PR
# after MiniPC preflight. Does not affect MD05/MD06 KisHttpsTransport callers.
MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED: Literal[False] = False


class HttpsAdapterError(RuntimeError):
    """Fixed error code only; never tokens, bodies, or OHLCV."""


@dataclass(frozen=True, slots=True)
class PhaseTimeouts:
    connect: float
    response: float
    body: float
    overall: float
    enforced: Literal[True] = True


def _require_positive(name: str, value: float) -> float:
    if type(value) not in (int, float) or value != value:
        raise HttpsAdapterError("MD08_C3_TRANSPORT_TIMEOUT_INVALID")
    if value == float("inf") or value == float("-inf") or value <= 0:
        raise HttpsAdapterError("MD08_C3_TRANSPORT_TIMEOUT_INVALID")
    return float(value)


def assert_pilot_raw_binding(
    *,
    key: str,
    exchange_mic: str,
    window: CalendarWindow,
) -> None:
    """Reject arbitrary path/TR/params; only pilot RAW daily binding."""
    if key not in (instrument_key("KR", "005930"), instrument_key("US", "AAPL")):
        raise HttpsAdapterError("MD08_C3_INSTRUMENT_OUTSIDE_PILOT")
    bound = bind_raw_daily_request(key=key, exchange_mic=exchange_mic, window=window)
    if bound.price_basis != "RAW":
        raise HttpsAdapterError("MD08_C3_RAW_REQUIRED")
    if (bound.market == "KR" and bound.path != KR_DAILY_PATH) or (
        bound.market == "US" and bound.path != US_DAILY_PATH
    ):
        raise HttpsAdapterError("MD08_C3_PATH_NOT_ALLOWED")
    if bound.market == "KR" and bound.params.get("FID_ORG_ADJ_PRC") != "1":
        raise HttpsAdapterError("MD08_C3_RAW_REQUIRED")
    if bound.market == "US" and bound.params.get("MODP") != "0":
        raise HttpsAdapterError("MD08_C3_RAW_REQUIRED")


class Md08KisHttpsAdapter:
    """Production KIS HTTPS client for MD08C3 — blocked until ops authorization.

    Marks ``md08c3_live_https_adapter=True`` (not synthetic). Cancellable via
    connection close. Phase + overall deadlines enforced on every call.
    """

    md08c3_live_https_adapter: Literal[True] = True
    md08c3_cancellable: Literal[True] = True
    md08c2_synthetic_transport: Literal[False] = False
    phase_timeouts_enforced: Literal[True] = True
    no_redirects: Literal[True] = True
    fixed_hostname: Literal[True] = True

    def __init__(
        self,
        *,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        response_timeout: float = DEFAULT_RESPONSE_TIMEOUT_SECONDS,
        body_timeout: float = DEFAULT_BODY_TIMEOUT_SECONDS,
        overall_timeout: float = DEFAULT_OVERALL_TIMEOUT_SECONDS,
        mono_clock: Callable[[], float] = time.monotonic,
        # Tests may inject a factory returning a connection-like object.
        connection_factory: Callable[..., object] | None = None,
        outbound_enabled: bool = False,
    ):
        self._connect = _require_positive("connect", connect_timeout)
        self._response = _require_positive("response", response_timeout)
        self._body = _require_positive("body", body_timeout)
        self._overall = _require_positive("overall", overall_timeout)
        # Overall deadline may truncate a phase budget via min(phase, remaining).
        self._mono = mono_clock
        self._factory = connection_factory
        self._outbound_enabled = bool(outbound_enabled)
        self._lock = threading.Lock()
        self._conn: object | None = None
        self._cancelled = False
        self._calls = 0
        self.phase_timeouts = PhaseTimeouts(
            connect=self._connect,
            response=self._response,
            body=self._body,
            overall=self._overall,
        )

    @property
    def outbound_enabled(self) -> bool:
        return self._outbound_enabled

    @property
    def call_count(self) -> int:
        return self._calls

    def cancel_in_flight(self) -> None:
        with self._lock:
            self._cancelled = True
            conn = self._conn
            self._conn = None
        if conn is not None:
            closer = getattr(conn, "close", None)
            if callable(closer):
                try:
                    closer()
                except OSError:
                    pass

    def _remaining(self, deadline: float) -> float:
        left = deadline - self._mono()
        if left <= 0:
            raise HttpsAdapterError("MD08_C3_TRANSPORT_TIMEOUT")
        return left

    def _require_not_cancelled(self) -> None:
        with self._lock:
            if self._cancelled:
                raise HttpsAdapterError("MD08_C3_TRANSPORT_CANCELLED")

    def __call__(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None = None,
        body: Mapping[str, str] | None = None,
    ) -> Mapping[str, object]:
        # Injected connection_factory paths are synthetic/loopback tests only.
        # The real HTTPSConnection factory (None) is hard-blocked until a
        # separate activation PR flips MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED.
        if self._factory is None and MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is not True:
            raise HttpsAdapterError("MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED")
        if not self._outbound_enabled:
            raise HttpsAdapterError("MD08_C3_LIVE_HTTPS_DISABLED")
        if (method, path) not in MD08_ALLOWED_CALLS:
            raise HttpsAdapterError("MD08_C3_PATH_NOT_ALLOWED")
        if (method, path) not in ALLOWED_CALLS:
            raise HttpsAdapterError("MD08_C3_PATH_NOT_ALLOWED")
        if method == "GET" and body is not None:
            raise HttpsAdapterError("MD08_C3_GET_BODY_NOT_ALLOWED")
        if method == "POST" and (params is not None or body is None):
            raise HttpsAdapterError("MD08_C3_INVALID_TOKEN_REQUEST")
        if params is not None and not all(
            isinstance(k, str) and isinstance(v, str) for k, v in params.items()
        ):
            raise HttpsAdapterError("MD08_C3_INVALID_QUERY")
        if body is not None and not all(
            isinstance(k, str) and isinstance(v, str) for k, v in body.items()
        ):
            raise HttpsAdapterError("MD08_C3_INVALID_BODY")
        # Host must remain the fixed production endpoint (no caller override).
        if not KIS_BASE.startswith(f"https://{KIS_HOSTNAME}:{KIS_PORT}"):
            raise HttpsAdapterError("MD08_C3_HOSTNAME_INVALID")

        self._require_not_cancelled()
        overall_deadline = self._mono() + self._overall
        # Absolute phase deadlines (not only overall-remaining).
        connect_deadline = self._mono() + self._connect
        query = ("?" + urlencode(params)) if params else ""
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        request_path = path + query
        connect_budget = min(
            self._connect,
            self._remaining(overall_deadline),
            self._remaining(connect_deadline),
        )

        with self._lock:
            self._cancelled = False
            if self._factory is not None:
                conn = self._factory(
                    KIS_HOSTNAME, KIS_PORT, timeout=connect_budget,
                )
            else:
                ctx = ssl.create_default_context()
                conn = HTTPSConnection(
                    KIS_HOSTNAME, KIS_PORT, timeout=connect_budget, context=ctx,
                )
            self._conn = conn
        self._calls += 1
        try:
            self._require_not_cancelled()
            connect = getattr(conn, "connect", None)
            if callable(connect):
                try:
                    connect()
                except (OSError, TimeoutError, socket.timeout) as exc:
                    raise HttpsAdapterError("MD08_C3_TRANSPORT_TIMEOUT") from exc
            self._remaining(min(overall_deadline, connect_deadline))

            # Absolute response-header deadline.
            response_deadline = self._mono() + self._response
            response_budget = min(
                self._response,
                self._remaining(overall_deadline),
                self._remaining(response_deadline),
            )
            sock = getattr(conn, "sock", None)
            if sock is not None and hasattr(sock, "settimeout"):
                sock.settimeout(response_budget)
            try:
                conn.request(  # type: ignore[union-attr]
                    method, request_path, body=payload, headers=dict(headers),
                )
                reply = conn.getresponse()  # type: ignore[union-attr]
            except (OSError, TimeoutError, socket.timeout) as exc:
                if self._cancelled:
                    raise HttpsAdapterError("MD08_C3_TRANSPORT_CANCELLED") from None
                raise HttpsAdapterError("MD08_C3_TRANSPORT_TIMEOUT") from exc
            self._remaining(min(overall_deadline, response_deadline))

            if not isinstance(reply, HTTPResponse) and not hasattr(reply, "status"):
                raise HttpsAdapterError("MD08_C3_TRANSPORT_FAILED")
            status = int(getattr(reply, "status"))
            if status in (301, 302, 303, 307, 308):
                raise HttpsAdapterError("MD08_C3_REDIRECT_REJECTED")
            if status != 200:
                raise HttpsAdapterError("MD08_C3_TRANSPORT_FAILED")

            # Absolute body deadline.
            body_deadline = self._mono() + self._body
            body_budget = min(
                self._body,
                self._remaining(overall_deadline),
                self._remaining(body_deadline),
            )
            if sock is not None and hasattr(sock, "settimeout"):
                sock.settimeout(body_budget)
            try:
                chunks: list[bytes] = []
                total = 0
                while True:
                    self._remaining(min(overall_deadline, body_deadline))
                    self._require_not_cancelled()
                    piece = reply.read(64 * 1024)  # type: ignore[union-attr]
                    if not piece:
                        break
                    total += len(piece)
                    if total > MAX_RESPONSE_BYTES:
                        raise HttpsAdapterError("MD08_C3_REPLY_TOO_LARGE")
                    chunks.append(piece)
                raw = b"".join(chunks)
            except HttpsAdapterError:
                raise
            except (OSError, TimeoutError, socket.timeout) as exc:
                if self._cancelled:
                    raise HttpsAdapterError("MD08_C3_TRANSPORT_CANCELLED") from None
                raise HttpsAdapterError("MD08_C3_TRANSPORT_TIMEOUT") from exc

            headers_obj = getattr(reply, "headers", None)
            content_type = ""
            if headers_obj is not None:
                content_type = str(headers_obj.get("Content-Type", "")).lower()
            # Content-Type is mandatory (empty/missing rejected).
            if not content_type.startswith("application/json"):
                raise HttpsAdapterError("MD08_C3_NON_JSON_REPLY")
            try:
                value = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise HttpsAdapterError("MD08_C3_INVALID_JSON") from exc
            if not isinstance(value, dict):
                raise HttpsAdapterError("MD08_C3_INVALID_RESPONSE")
            self._remaining(overall_deadline)
            return value
        except HttpsAdapterError:
            raise
        except Exception as exc:
            if self._cancelled:
                raise HttpsAdapterError("MD08_C3_TRANSPORT_CANCELLED") from None
            raise HttpsAdapterError("MD08_C3_TRANSPORT_FAILED") from exc
        finally:
            with self._lock:
                self._conn = None
            closer = getattr(conn, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass


__all__ = (
    "DEFAULT_BODY_TIMEOUT_SECONDS",
    "DEFAULT_CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_OVERALL_TIMEOUT_SECONDS",
    "DEFAULT_RESPONSE_TIMEOUT_SECONDS",
    "KIS_HOSTNAME",
    "KIS_PORT",
    "MD08_ALLOWED_CALLS",
    "MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED",
    "PHASE_BUDGETS_APPLIED",
    "PHASE_KERNEL_HARD_CUT_VERIFIED",
    "PHASE_TIMEOUTS_ENFORCED",
    "POLICY_VERSION",
    "HttpsAdapterError",
    "Md08KisHttpsAdapter",
    "PhaseTimeouts",
    "assert_pilot_raw_binding",
)
