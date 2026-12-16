"""MD08C2: long-history collector adapter + persistence (default OFF).

Builds on MD08C1 ``Md08ExecutionSafetyController``. Provides:
- Finite **in-flight** transport timeouts with **cancel + worker termination**
  before returning (shared flock must not release while outbound worker lives)
- Explicit synthetic/test transport contract; live HTTPS gated by C3 ops auth
- Pilot-only DB identity binding (005930/XKRX/KRW, AAPL/XNAS/USD) to fixed 365d
- Pre-HTTP + pre-persist identity/active checks; hold_lock revalidation before DB
- Parse/validate → reference PriceBar persist → DbCommitProof / ConflictFailureRef

CLI/ops process isolation lives in MD08C3. Live KIS/token/ops/DB migration still
require separate owner approval. ``live_activation_timeouts_ready`` constants
alone are never a live PASS.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from http.client import HTTPConnection
import json
import os
from typing import Callable, Literal, Mapping, Protocol
from uuid import UUID
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.kis_readonly import KisCredentials, KisHttpsTransport, Transport
from app.market_data import (
    DailyBarBatch,
    InstrumentIdentity,
    MarketDataContractError,
    normalize_kis_daily_response,
)
from app.md08_execution_safety import (
    C3_PROCESS_HARD_TIMEOUT_REQUIRED,
    DEFAULT_TRANSPORT_TIMEOUT_SECONDS,
    ENV_ALLOW_NEW_TOKEN,
    ENV_ENABLED,
    ExecutionSafetyError,
    LIVE_ACTIVATION_REQUIRES_C2_C3_TIMEOUTS,
    Md08ExecutionSafetyController,
    ScheduleProvider,
    bind_raw_daily_request,
)
from app.md08_process_isolation import (
    C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED as _C3_HARD_TIMEOUT_FLAG,
)
from app.md08_long_history_planner import (
    MD08C_CONTRACT,
    CalendarWindow,
    PilotApproval,
    classify_provider_reply_coverage,
    validate_pilot_approval,
)
from app.md08_progress_store import (
    ConflictFailureRef,
    DbCommitProof,
    Md08ProgressStore,
    ProgressRecord,
    ProgressStoreError,
    instrument_key,
)
from app.portfolio_models import Instrument
from app.price_quality import PriceBarQualityError, validate_reference_batch
from app.price_repository import PriceBarStorageError, PriceBarWriteResult, insert_reference_daily_batch

POLICY_VERSION = "MD08C2_COLLECTOR_V1"
ENV_OPS_LIVE_HTTPS = "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED"
ENV_OWNER_APPROVAL_ID = "FOLIOSENTRY_MD08_OWNER_APPROVAL_ID"
ENABLED_VALUE = "yes"

# C2 delivers finite in-flight transport timeout+cancel. C1 pre-call alone is NOT enough.
C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED = True
# C3 process hard timeout is implemented (see md08_process_isolation). Ops live
# HTTPS still requires verified env + separate owner approval — not constants.
C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED = bool(_C3_HARD_TIMEOUT_FLAG) and True
# Constant flags alone never authorize live HTTPS / ops activation.
LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE = False

DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_RESPONSE_TIMEOUT_SECONDS = 10.0
DEFAULT_BODY_TIMEOUT_SECONDS = 10.0
DEFAULT_OVERALL_TIMEOUT_SECONDS = DEFAULT_TRANSPORT_TIMEOUT_SECONDS  # 15.0
# After cancel, wait for worker exit before returning (flock safety).
# Grace is only a cancel-retry cadence hint — C2 never returns while the worker
# is still alive (that would release shared flocks). Stuck workers require C3
# process hard timeout / isolation to kill the whole process.
WORKER_TERMINATION_GRACE_SECONDS = 5.0
# Overall deadline is the enforced in-flight timeout. Phase budgets
# (connect/response/body) are declared caps for synthetic C2 paths; live C3
# HTTPS adapter enforces phase cuts separately (PHASE_TIMEOUTS_ENFORCED on adapter).
ENFORCED_TIMEOUT_KIND = "OVERALL_DEADLINE"
PHASE_TIMEOUTS_ENFORCED = False

# Fixed pilot DB identities — arbitrary instrument/exchange/span forbidden.
PILOT_DB_IDENTITIES: Mapping[str, InstrumentIdentity] = {
    instrument_key("KR", "005930"): InstrumentIdentity("KR", "XKRX", "005930", "KRW"),
    instrument_key("US", "AAPL"): InstrumentIdentity("US", "XNAS", "AAPL", "USD"),
}
PILOT_EXCHANGE_MIC: Mapping[str, str] = {
    instrument_key("KR", "005930"): "XKRX",
    instrument_key("US", "AAPL"): "XNAS",
}


class CollectorError(RuntimeError):
    """Fixed error code only; never OHLCV, secrets, or upstream bodies."""


@dataclass(frozen=True, slots=True)
class BoundPilotInstrument:
    """Approved pilot instrument bound to a concrete DB row identity."""

    key: str
    instrument_id: UUID
    identity: InstrumentIdentity
    target_span_days: Literal[365] = 365


@dataclass(frozen=True, slots=True)
class WindowCollectionResult:
    key: str
    window: CalendarWindow
    coverage_code: str
    coverage_verified: Literal[False]
    history_end_proven: Literal[False]
    inserted: int
    unchanged: int
    # After crash recovery / same-window replay, these are NOT exact first-insert counts.
    counts_are_exact_first_insert: Literal[False]
    processing_complete: bool
    unverified_coverage: bool
    outcome: Literal[
        "STORED_AND_ADVANCED",
        "EMPTY_ADVANCED_UNVERIFIED",
        "SHORT_ADVANCED_UNVERIFIED",
        "AMBIGUOUS_ADVANCED_UNVERIFIED",
        "CONFLICT_ROLLED_BACK",
        "COVERAGE_STOP",
    ]
    progress: ProgressRecord
    # FakeStore/synthetic empty_commit is never a verified database commit proof.
    empty_commit_is_verified_db_commit: Literal[False] = False


class SessionFactory(Protocol):
    def __call__(self) -> Session: ...


class InstrumentResolver(Protocol):
    def __call__(self, key: str) -> BoundPilotInstrument: ...


class PersistBatch(Protocol):
    """Caller-owned persist. Must commit on success; raise PriceBarStorageError on conflict.

    FakeStore callbacks are **synthetic** and must not be cited as PostgreSQL
    commit/rollback proof. Real DB proof lives in isolated folio_ci CI only.
    """

    def __call__(
        self,
        bound: BoundPilotInstrument,
        batch: DailyBarBatch,
        *,
        now: datetime,
    ) -> PriceBarWriteResult: ...


class EmptyCommit(Protocol):
    """Explicit empty-window unit-of-work. No silent no-op default.

    Real path: open Session + begin/commit. Synthetic tests must pass an
    explicit EmptyCommit; FakeStore empty_commit is not a DB proof.
    """

    def __call__(self) -> None: ...


class CancellableTransport(Protocol):
    """Transport that can force-end an in-flight call so the worker thread exits."""

    md08c2_synthetic_transport: Literal[True]
    md08c2_cancellable: Literal[True]

    def cancel_in_flight(self) -> None: ...

    def __call__(
        self, method: str, path: str, headers: Mapping[str, str],
        params: Mapping[str, str] | None = None,
        body: Mapping[str, str] | None = None,
    ) -> Mapping[str, object]: ...


def live_activation_timeouts_ready() -> bool:
    """Both timeout gates implemented — still NOT ops/live HTTPS authorization."""
    return (
        C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED
        and C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED
        and LIVE_ACTIVATION_REQUIRES_C2_C3_TIMEOUTS
        and C3_PROCESS_HARD_TIMEOUT_REQUIRED
    )


def _env_yes(name: str) -> bool:
    return os.environ.get(name, "no").strip().lower() == ENABLED_VALUE


def ops_live_https_authorized() -> bool:
    """Live MD08 HTTPS authorization (still blocked until activation PR).

    MD08C3 offline runtime: ``MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED`` is False,
    so env / permit / outbound_enabled alone cannot authorize real MD08→KIS
    HTTPS. A separate activation PR (after MiniPC preflight) must flip that
    constant; then C2+C3 timeouts, MD08 enabled, ops-live env, and owner
    approval id are still required. Does not gate MD05/MD06 transports.
    """
    # Local import avoids import cycles at module load.
    from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED

    if MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is not True:
        return False
    if LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE:
        return False
    if not C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED:
        return False
    if not C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED:
        return False
    if not LIVE_ACTIVATION_REQUIRES_C2_C3_TIMEOUTS:
        return False
    if not C3_PROCESS_HARD_TIMEOUT_REQUIRED:
        return False
    if not _env_yes(ENV_ENABLED):
        return False
    if not _env_yes(ENV_OPS_LIVE_HTTPS):
        return False
    approval_id = os.environ.get(ENV_OWNER_APPROVAL_ID, "").strip()
    if not approval_id:
        return False
    return True


def assert_c2_does_not_alone_authorize_live() -> None:
    # C2 finite timeout alone must never imply ops authorization.
    if C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED and not _env_yes(ENV_OPS_LIVE_HTTPS):
        if ops_live_https_authorized():
            raise CollectorError("MD08_C2_LIVE_GATE_UNEXPECTED")
        return
    if live_activation_timeouts_ready() and not ops_live_https_authorized():
        return  # timeouts ready ≠ live authorized
    if ops_live_https_authorized() and not (
        _env_yes(ENV_ENABLED) and _env_yes(ENV_OPS_LIVE_HTTPS)
    ):
        raise CollectorError("MD08_C2_LIVE_GATE_UNEXPECTED")


def bind_pilot_instrument(
    *,
    key: str,
    instrument_id: UUID,
    market: str,
    exchange_mic: str,
    symbol: str,
    currency: str,
    active: bool,
) -> BoundPilotInstrument:
    """Bind a DB row to the fixed pilot identity. Rejects arbitrary instruments."""
    if key not in PILOT_DB_IDENTITIES:
        raise CollectorError("MD08_C2_INSTRUMENT_OUTSIDE_PILOT")
    expected = PILOT_DB_IDENTITIES[key]
    if not isinstance(instrument_id, UUID):
        raise CollectorError("MD08_C2_INSTRUMENT_ID_INVALID")
    if not active:
        raise CollectorError("MD08_C2_INSTRUMENT_INACTIVE")
    if (market, exchange_mic, symbol, currency) != (
        expected.market, expected.exchange_mic, expected.symbol, expected.currency,
    ):
        raise CollectorError("MD08_C2_INSTRUMENT_IDENTITY_MISMATCH")
    if instrument_key(market, symbol) != key:
        raise CollectorError("MD08_C2_INSTRUMENT_KEY_MISMATCH")
    if PILOT_EXCHANGE_MIC[key] != exchange_mic:
        raise CollectorError("MD08_C2_EXCHANGE_IDENTITY_REQUIRED")
    return BoundPilotInstrument(
        key=key, instrument_id=instrument_id, identity=expected, target_span_days=365,
    )


def _is_c3_live_adapter(transport: object) -> bool:
    """Only the real Md08KisHttpsAdapter class qualifies — marker attrs alone fail."""
    # Local import avoids cycles at module load.
    from app.md08_https_adapter import Md08KisHttpsAdapter

    return isinstance(transport, Md08KisHttpsAdapter)


def require_synthetic_transport(transport: object) -> None:
    """Reject live HTTPS unless C3 ops authorization + real Md08KisHttpsAdapter."""
    if isinstance(transport, FiniteInFlightTransport):
        require_synthetic_transport(transport.inner)
        return
    if isinstance(transport, KisHttpsTransport) and not _is_c3_live_adapter(transport):
        raise CollectorError("MD08_C2_LIVE_HTTPS_BLOCKED_UNTIL_C3")
    if _is_c3_live_adapter(transport):
        if not ops_live_https_authorized():
            raise CollectorError("MD08_C3_LIVE_HTTPS_NOT_AUTHORIZED")
        if not getattr(transport, "md08c3_cancellable", False):
            raise CollectorError("MD08_C3_TRANSPORT_NOT_CANCELLABLE")
        return
    # Marker-only impostors (arbitrary objects with md08c3_live_https_adapter=True).
    if getattr(transport, "md08c3_live_https_adapter", False) and not _is_c3_live_adapter(
        transport
    ):
        raise CollectorError("MD08_C3_LIVE_ADAPTER_IMPOSTOR")
    if not getattr(transport, "md08c2_synthetic_transport", False):
        raise CollectorError("MD08_C2_SYNTHETIC_TRANSPORT_REQUIRED")


def require_transport_for_mode(transport: object, *, live: bool) -> None:
    """Ops live path requires activation + authorized real C3 adapter; tests use synthetic."""
    if live:
        from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED

        if MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is not True:
            raise CollectorError("MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED")
        if not ops_live_https_authorized():
            raise CollectorError("MD08_C3_LIVE_HTTPS_NOT_AUTHORIZED")
        if isinstance(transport, FiniteInFlightTransport):
            require_transport_for_mode(transport.inner, live=True)
            return
        if not _is_c3_live_adapter(transport):
            if getattr(transport, "md08c3_live_https_adapter", False):
                raise CollectorError("MD08_C3_LIVE_ADAPTER_IMPOSTOR")
            raise CollectorError("MD08_C3_LIVE_ADAPTER_REQUIRED")
        if not getattr(transport, "outbound_enabled", False):
            raise CollectorError("MD08_C3_LIVE_HTTPS_DISABLED")
        return
    require_synthetic_transport(transport)


class CooperativeCancelTransport:
    """Synthetic transport wrapper: cancel sets an event the inner may observe."""

    md08c2_synthetic_transport: Literal[True] = True
    md08c2_cancellable: Literal[True] = True

    def __init__(self, inner: Transport, *, cancel_event: threading.Event | None = None):
        if isinstance(inner, KisHttpsTransport) and not _is_c3_live_adapter(inner):
            raise CollectorError("MD08_C2_LIVE_HTTPS_BLOCKED_UNTIL_C3")
        if _is_c3_live_adapter(inner):
            raise CollectorError("MD08_C3_LIVE_ADAPTER_NOT_SYNTHETIC")
        if not getattr(inner, "md08c2_synthetic_transport", False):
            raise CollectorError("MD08_C2_SYNTHETIC_TRANSPORT_REQUIRED")
        self._inner = inner
        self.cancel_event = cancel_event or threading.Event()
        attach = getattr(inner, "attach_cancel_event", None)
        if callable(attach):
            attach(self.cancel_event)

    def cancel_in_flight(self) -> None:
        self.cancel_event.set()
        cancel = getattr(self._inner, "cancel_in_flight", None)
        if callable(cancel):
            cancel()

    def __call__(self, method, path, headers, params=None, body=None):
        if self.cancel_event.is_set():
            raise CollectorError("MD08_C2_TRANSPORT_CANCELLED")
        return self._inner(method, path, headers, params=params, body=body)


class CancellableLoopbackHttpTransport:
    """Loopback-only HTTP client with owned connection close on cancel.

    For local mock-server tests (delayed headers/body/trickle). Not KIS live.
    """

    md08c2_synthetic_transport: Literal[True] = True
    md08c2_cancellable: Literal[True] = True

    def __init__(self, host: str, port: int, *, timeout: float = 15.0):
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise CollectorError("MD08_C2_LOOPBACK_HOST_REQUIRED")
        if type(port) is not int or not 1 <= port <= 65535:
            raise CollectorError("MD08_C2_LOOPBACK_PORT_INVALID")
        if type(timeout) not in (int, float) or timeout <= 0:
            raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT_INVALID")
        self._host = host
        self._port = port
        self._timeout = float(timeout)
        self._lock = threading.Lock()
        self._conn: HTTPConnection | None = None
        self._cancelled = False

    def cancel_in_flight(self) -> None:
        with self._lock:
            self._cancelled = True
            conn = self._conn
            self._conn = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def __call__(self, method, path, headers, params=None, body=None):
        with self._lock:
            if self._cancelled:
                raise CollectorError("MD08_C2_TRANSPORT_CANCELLED")
            conn = HTTPConnection(self._host, self._port, timeout=self._timeout)
            self._conn = conn
        try:
            query = ("?" + urlencode(params)) if params else ""
            payload = json.dumps(body).encode("utf-8") if body is not None else None
            conn.request(method, path + query, body=payload, headers=dict(headers))
            reply = conn.getresponse()
            if reply.status != 200:
                raise CollectorError("MD08_C2_TRANSPORT_FAILED")
            raw = reply.read(512 * 1024 + 1)
            if len(raw) > 512 * 1024:
                raise CollectorError("MD08_C2_TRANSPORT_FAILED")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise CollectorError("MD08_C2_TRANSPORT_FAILED")
            return value
        except CollectorError:
            raise
        except (OSError, TimeoutError, ValueError, HTTPError, URLError, json.JSONDecodeError):
            if self._cancelled:
                raise CollectorError("MD08_C2_TRANSPORT_CANCELLED") from None
            raise CollectorError("MD08_C2_TRANSPORT_FAILED") from None
        finally:
            with self._lock:
                self._conn = None
            try:
                conn.close()
            except Exception:
                pass


class FiniteInFlightTransport:
    """In-flight finite timeout with cancel + worker termination before return.

    Unlike C1 ``_TimeoutTransport`` (pre-call only), this wrapper:
    1. Caps overall monotonic deadline during the call (**enforced** timeout),
    2. On overrun calls ``cancel_in_flight`` on a cancellable synthetic transport,
    3. **Never returns while the worker thread is still alive** — so callers must
       not release shared KIS/MD06 flocks mid-request.

    Phase connect/response/body values are **declared budgets only**
    (``PHASE_TIMEOUTS_ENFORCED=False``). They are not separate mid-request cuts;
    the join uses the overall deadline. Live adapters / C3 may wire true phase
    cuts later.

    Cancel-unresponsive workers: C2 keeps waiting (cancel retries) until exit.
    Raising while the worker lives is forbidden (would release flocks). Process
    kill of a permanently stuck worker is **C3 process hard timeout / isolation**.

    Live C3 ``Md08KisHttpsAdapter`` is allowed only when ops-authorized.
    Bare ``KisHttpsTransport`` remains rejected.
    """

    c2_finite_in_flight_timeout: Literal[True] = True
    c1_precall_only_insufficient: Literal[True] = True
    enforced_timeout_kind: Literal["OVERALL_DEADLINE"] = "OVERALL_DEADLINE"
    # Cancel-unresponsive workers require C3 process isolation — not a C2 raise.
    cancel_unresponsive_requires_c3_process_isolation: Literal[True] = True

    def __init__(
        self,
        inner: Transport,
        *,
        overall_deadline_mono: float,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        response_timeout: float = DEFAULT_RESPONSE_TIMEOUT_SECONDS,
        body_timeout: float = DEFAULT_BODY_TIMEOUT_SECONDS,
        mono_clock: Callable[[], float] = time.monotonic,
        termination_grace_seconds: float = WORKER_TERMINATION_GRACE_SECONDS,
        allow_live_adapter: bool = False,
    ):
        if allow_live_adapter and _is_c3_live_adapter(inner):
            if not ops_live_https_authorized():
                raise CollectorError("MD08_C3_LIVE_HTTPS_NOT_AUTHORIZED")
            if not getattr(inner, "md08c3_cancellable", False):
                raise CollectorError("MD08_C3_TRANSPORT_NOT_CANCELLABLE")
            self.md08c2_synthetic_transport = False  # type: ignore[assignment]
            self.phase_timeouts_enforced = True  # type: ignore[assignment]
        else:
            require_synthetic_transport(inner)
            self.md08c2_synthetic_transport = True  # type: ignore[assignment]
            self.phase_timeouts_enforced = PHASE_TIMEOUTS_ENFORCED  # type: ignore[assignment]
            if not getattr(inner, "md08c2_cancellable", False):
                raise CollectorError("MD08_C2_TRANSPORT_NOT_CANCELLABLE")
        for value in (connect_timeout, response_timeout, body_timeout, overall_deadline_mono):
            if type(value) not in (int, float) or value != value:
                raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT_INVALID")
            if value == float("inf") or value == float("-inf"):
                raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT_INVALID")
        if connect_timeout <= 0 or response_timeout <= 0 or body_timeout <= 0:
            raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT_INVALID")
        if type(termination_grace_seconds) not in (int, float) or termination_grace_seconds <= 0:
            raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT_INVALID")
        self._inner = inner
        self._deadline = float(overall_deadline_mono)
        self._connect = float(connect_timeout)
        self._response = float(response_timeout)
        self._body = float(body_timeout)
        self._mono = mono_clock
        self._grace = float(termination_grace_seconds)
        self._worker_alive_after_timeout = False
        self._cancel_unresponsive_observed = False
        self._allow_live_adapter = bool(allow_live_adapter)
        # Declared phase budgets — live adapter also enforces its own phase cuts.
        self.phase_timeouts = {
            "connect": self._connect,
            "response": self._response,
            "body": self._body,
        }
        assert self.enforced_timeout_kind == ENFORCED_TIMEOUT_KIND

    @property
    def inner(self) -> Transport:
        return self._inner

    @property
    def remaining_seconds(self) -> float:
        return self._deadline - self._mono()

    @property
    def worker_terminated_after_timeout(self) -> bool:
        """True when a timeout path confirmed the worker thread exited."""
        return not self._worker_alive_after_timeout

    @property
    def cancel_unresponsive_observed(self) -> bool:
        """True if cancel grace elapsed while the worker was still alive."""
        return self._cancel_unresponsive_observed

    def cancel_in_flight(self) -> None:
        """Best-effort cancel. Exceptions must not abort wait-for-exit."""
        cancel = getattr(self._inner, "cancel_in_flight", None)
        if not callable(cancel):
            return
        try:
            cancel()
        except Exception:
            # Cancel failures are swallowed so the wait-for-exit contract holds.
            return

    def _wait_worker_exit_until_done(self, thread: threading.Thread) -> None:
        """Block until worker exits. Never return while the worker is alive.

        Grace only paces cancel retries. After grace, keep waiting — C3 process
        isolation is required to kill a permanently stuck process; C2 must not
        raise ``WORKER_NOT_TERMINATED`` (that would unwind and release flocks).
        """
        grace_deadline = self._mono() + self._grace
        while thread.is_alive():
            self.cancel_in_flight()
            if self._mono() >= grace_deadline:
                self._cancel_unresponsive_observed = True
                self._worker_alive_after_timeout = True
            thread.join(timeout=0.1)
        self._worker_alive_after_timeout = False

    def __call__(self, method, path, headers, params=None, body=None):
        if self._allow_live_adapter and _is_c3_live_adapter(self._inner):
            if not ops_live_https_authorized():
                raise CollectorError("MD08_C3_LIVE_HTTPS_NOT_AUTHORIZED")
        else:
            require_synthetic_transport(self._inner)
        remaining = self.remaining_seconds
        if remaining <= 0:
            raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT")
        # Phase budgets are advisory metadata only for synthetic paths.
        # Enforced cut is the overall deadline via join(timeout=remaining).
        # Live C3 adapter additionally enforces its own connect/response/body.
        if min(self._connect, self._response, self._body) <= 0:
            raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT")

        box: dict[str, object] = {}

        def worker() -> None:
            try:
                box["result"] = self._inner(
                    method, path, headers, params=params, body=body,
                )
            except Exception as exc:  # noqa: BLE001 — re-raised on join side
                box["error"] = exc

        thread = threading.Thread(target=worker, name="md08c2-transport", daemon=True)
        thread.start()
        thread.join(timeout=remaining)
        if thread.is_alive():
            self.cancel_in_flight()
            # Must not raise while alive — flock release would race outbound I/O.
            self._wait_worker_exit_until_done(thread)
            raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT")
        if self._mono() > self._deadline:
            raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT")
        if "error" in box:
            exc = box["error"]
            assert isinstance(exc, BaseException)
            raise exc
        if "result" not in box:
            raise CollectorError("MD08_C2_TRANSPORT_FAILED")
        result = box["result"]
        if not isinstance(result, Mapping):
            raise CollectorError("MD08_C2_TRANSPORT_FAILED")
        return result


def wrap_finite_in_flight(
    inner: Transport,
    *,
    overall_timeout_seconds: float = DEFAULT_OVERALL_TIMEOUT_SECONDS,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
    response_timeout: float = DEFAULT_RESPONSE_TIMEOUT_SECONDS,
    body_timeout: float = DEFAULT_BODY_TIMEOUT_SECONDS,
    mono_clock: Callable[[], float] = time.monotonic,
    termination_grace_seconds: float = WORKER_TERMINATION_GRACE_SECONDS,
    allow_live_adapter: bool = False,
) -> FiniteInFlightTransport:
    live = bool(allow_live_adapter and _is_c3_live_adapter(inner))
    if live:
        if not ops_live_https_authorized():
            raise CollectorError("MD08_C3_LIVE_HTTPS_NOT_AUTHORIZED")
    else:
        require_synthetic_transport(inner)
        if isinstance(inner, KisHttpsTransport) and not _is_c3_live_adapter(inner):
            raise CollectorError("MD08_C2_LIVE_HTTPS_BLOCKED_UNTIL_C3")
    if type(overall_timeout_seconds) not in (int, float) or overall_timeout_seconds <= 0:
        raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT_INVALID")
    # Ensure cancellable: wrap non-cancellable synthetics with CooperativeCancel.
    if not live and not getattr(inner, "md08c2_cancellable", False):
        inner = CooperativeCancelTransport(inner)
    deadline = mono_clock() + float(overall_timeout_seconds)
    return FiniteInFlightTransport(
        inner,
        overall_deadline_mono=deadline,
        connect_timeout=connect_timeout,
        response_timeout=response_timeout,
        body_timeout=body_timeout,
        mono_clock=mono_clock,
        termination_grace_seconds=termination_grace_seconds,
        allow_live_adapter=live,
    )


def parse_and_validate_window_batch(
    payload: Mapping[str, object],
    *,
    identity: InstrumentIdentity,
    window: CalendarWindow,
    fetched_at: datetime,
) -> DailyBarBatch:
    """Normalize KR/US OHLCV; US older BYMD filtered; after-end/future fail-closed.

    US max rows / depth / continuation remain UNCONFIRMED — no auto pagination
    or retry. Duplicate / identity / RAW failures fail closed.
    """
    try:
        batch = normalize_kis_daily_response(
            payload, identity=identity, price_basis="RAW", fetched_at=fetched_at,
        )
    except MarketDataContractError as exc:
        raise CollectorError("MD08_C2_PARSE_REJECTED") from exc
    if batch.instrument != identity:
        raise CollectorError("MD08_C2_BATCH_IDENTITY_MISMATCH")

    after_end = tuple(b for b in batch.bars if b.session_date > window.end)
    if after_end:
        # Abnormal: provider returned dates after requested window end.
        raise CollectorError("MD08_C2_DATE_AFTER_WINDOW_END")
    before_start = tuple(b for b in batch.bars if b.session_date < window.start)
    in_window = tuple(
        b for b in batch.bars if window.start <= b.session_date <= window.end
    )
    if identity.market == "US":
        # Known BYMD behavior: older rows may appear — drop, do not store.
        filtered = DailyBarBatch(instrument=identity, bars=in_window)
    elif before_start:
        raise CollectorError("MD08_C2_DATE_OUT_OF_WINDOW")
    else:
        filtered = batch
    if any(not window.start <= bar.session_date <= window.end for bar in filtered.bars):
        raise CollectorError("MD08_C2_DATE_OUT_OF_WINDOW")
    try:
        validate_reference_batch(filtered, now=fetched_at)
    except PriceBarQualityError as exc:
        raise CollectorError("MD08_C2_OHLCV_REJECTED") from exc
    return filtered


@dataclass(frozen=True, slots=True)
class _PersistHooks:
    """Test-only fault injection around commit / progress save."""

    before_commit: Callable[[], None] | None = None
    after_commit_before_progress: Callable[[], None] | None = None
    after_progress: Callable[[], None] | None = None


def revalidate_instrument_row(
    session: Session, bound: BoundPilotInstrument, *, for_update: bool = True,
) -> None:
    """Re-check DB identity/active under the caller's transaction."""
    stmt = select(Instrument).where(Instrument.id == bound.instrument_id)
    if for_update:
        stmt = stmt.with_for_update()
    row = session.scalars(stmt).one_or_none()
    if row is None:
        raise CollectorError("MD08_C2_INSTRUMENT_NOT_FOUND")
    if not row.active:
        raise CollectorError("MD08_C2_INSTRUMENT_INACTIVE")
    expected = bound.identity
    if (
        row.market != expected.market
        or row.exchange_mic != expected.exchange_mic
        or row.normalized_symbol != expected.symbol
        or row.currency != expected.currency
    ):
        raise CollectorError("MD08_C2_INSTRUMENT_IDENTITY_MISMATCH")


class Md08LongHistoryCollector:
    """Default-OFF long-history engine on top of the C1 controller.

    CLI / process hard timeout / Compose overlay live in MD08C3.
    """

    def __init__(
        self,
        *,
        controller: Md08ExecutionSafetyController,
        progress_store: Md08ProgressStore,
        resolve_instrument: InstrumentResolver,
        approval: PilotApproval,
        persist_batch: PersistBatch | None = None,
        empty_commit: EmptyCommit | None = None,
        session_factory: SessionFactory | None = None,
        enabled: bool | None = None,
        overall_timeout_seconds: float = DEFAULT_OVERALL_TIMEOUT_SECONDS,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        response_timeout: float = DEFAULT_RESPONSE_TIMEOUT_SECONDS,
        body_timeout: float = DEFAULT_BODY_TIMEOUT_SECONDS,
        mono_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] | None = None,
        stop_on_empty: bool = False,
        hooks: _PersistHooks | None = None,
        ops_path: bool = False,
        restricted_ci_persistence: bool = False,
    ):
        validate_pilot_approval(approval)
        self._ctrl = controller
        self._store = progress_store
        self._resolve = resolve_instrument
        self._approval = approval
        self._session_factory = session_factory
        self._ops_path = bool(ops_path)
        if type(restricted_ci_persistence) is not bool:
            raise CollectorError("MD08_F2D3_ISOLATED_FIXTURE_REQUIRED")
        self._restricted_ci = restricted_ci_persistence
        self._restricted_deadline = None
        self._restricted_socket_dir = None
        self._restricted_scope = None
        if self._restricted_ci:
            from app.md08_c5f2d3_protocol import require_fixture
            require_fixture()
            if not self._ops_path or session_factory is None or persist_batch is not None or empty_commit is not None:
                raise CollectorError("MD08_F2D3_ISOLATED_FIXTURE_REQUIRED")
        if self._ops_path:
            # Ops path: session_factory only — FakeStore / arbitrary persist forbidden.
            if persist_batch is not None or empty_commit is not None:
                raise CollectorError("MD08_C3_OPS_FAKE_PERSIST_FORBIDDEN")
            if session_factory is None:
                raise CollectorError("MD08_C3_SESSION_FACTORY_REQUIRED")
            if not getattr(resolve_instrument, "md08c3_db_resolver", False):
                raise CollectorError("MD08_C3_OPS_RESOLVER_REQUIRED")
        if persist_batch is not None:
            self._persist_batch = persist_batch
        elif session_factory is not None:
            self._persist_batch = self._default_persist
        else:
            raise CollectorError("MD08_C2_PERSIST_REQUIRED")
        # No silent empty_commit no-op — empty windows need an explicit contract.
        if empty_commit is not None:
            self._empty_commit = empty_commit
        elif session_factory is not None:
            self._empty_commit = self._default_empty_commit
        else:
            raise CollectorError("MD08_C2_EMPTY_COMMIT_REQUIRED")
        if enabled is None:
            self._enabled = os.environ.get(ENV_ENABLED, "no").strip().lower() == "yes"
        else:
            self._enabled = bool(enabled)
        self._overall_timeout = float(overall_timeout_seconds)
        self._connect = float(connect_timeout)
        self._response = float(response_timeout)
        self._body = float(body_timeout)
        self._mono = mono_clock
        self._wall = wall_clock or (lambda: datetime.now(timezone.utc))
        self._stop_on_empty = bool(stop_on_empty)
        self._hooks = hooks or _PersistHooks()
        assert MD08C_CONTRACT.c2_collector_adapter_default_off is True
        assert C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED is True
        assert C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED is True
        assert LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE is False
        assert_c2_does_not_alone_authorize_live()

    def _assert_restricted_scope(self, session: Session) -> None:
        from app.md08_c5f2c2_restricted_db import require_approved_window, require_ci_restricted_session
        from app.md08_c5f2d3_protocol import require_fixture, require_time
        require_fixture()
        require_time(self._restricted_deadline)
        require_ci_restricted_session(session, socket_directory=self._restricted_socket_dir)
        if self._restricted_scope is None:
            raise CollectorError("MD08_F2D4_WINDOW_DENIED")
        require_approved_window(session, **self._restricted_scope)

    def _default_persist(
        self, bound: BoundPilotInstrument, batch: DailyBarBatch, *, now: datetime,
    ) -> PriceBarWriteResult:
        if self._session_factory is None:
            raise CollectorError("MD08_C2_PERSIST_REQUIRED")
        session = self._session_factory()
        try:
            with session.begin():
                if self._restricted_ci:
                    from app.md08_c5f2c2_restricted_db import persist_restricted_reference_batch
                    from app.md08_c5f2d3_protocol import require_fixture
                    require_fixture()
                    self._assert_restricted_scope(session)
                    window = self._require_current_window_matches_plan(bound.key, bound)
                    if any(not window.start <= bar.session_date <= window.end for bar in batch.bars):
                        raise CollectorError("MD08_C2_DATE_OUT_OF_WINDOW")
                    return persist_restricted_reference_batch(
                        session, bound, batch, now=now, allow_write=True,
                        approval_id=self._restricted_scope["approval_id"],
                        job_id=self._restricted_scope["job_id"],
                        attempt_id=self._restricted_scope["attempt_id"], window=window,
                    )
                revalidate_instrument_row(session, bound, for_update=True)
                return insert_reference_daily_batch(
                    session, bound.instrument_id, batch, now=now, allow_write=True,
                )
        finally:
            session.close()

    def _default_empty_commit(self) -> None:
        if self._session_factory is None:
            raise CollectorError("MD08_C2_EMPTY_COMMIT_REQUIRED")
        session = self._session_factory()
        try:
            with session.begin():
                if self._restricted_ci:
                    from app.md08_c5f2d3_protocol import require_fixture
                    require_fixture()
                    # Empty windows must still match the administrator scope.
                    self._assert_restricted_scope(session)
        finally:
            session.close()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def policy_version(self) -> str:
        return POLICY_VERSION

    @property
    def live_activation_allowed(self) -> bool:
        """C2 alone never authorizes live; constants alone never PASS."""
        return ops_live_https_authorized()

    def _require_enabled(self) -> None:
        if not self._enabled:
            raise CollectorError("MD08_C2_DISABLED")

    def _resolve_bound(self, key: str) -> BoundPilotInstrument:
        bound = self._resolve(key)
        if bound.key != key:
            raise CollectorError("MD08_C2_INSTRUMENT_KEY_MISMATCH")
        expected = PILOT_DB_IDENTITIES.get(key)
        if expected is None or bound.identity != expected:
            raise CollectorError("MD08_C2_INSTRUMENT_IDENTITY_MISMATCH")
        if bound.target_span_days != 365:
            raise CollectorError("MD08_C2_SPAN_NOT_FIXED_365D")
        return bound

    def _require_current_window_matches_plan(
        self, key: str, bound: BoundPilotInstrument,
    ) -> CalendarWindow:
        window = self._store.current_window(key)
        if window is None:
            raise CollectorError("MD08_C2_NO_CURRENT_WINDOW")
        progress = self._store.load_progress(key)
        if progress.instrument_key != bound.key:
            raise CollectorError("MD08_C2_INSTRUMENT_KEY_MISMATCH")
        job = self._store.load_job()
        if job.target_depth != "1Y" or job.approval_scope != "PILOT_1Y_005930_AAPL":
            raise CollectorError("MD08_C2_APPROVAL_SCOPE_MISMATCH")
        if job.approval_id != self._approval.approval_id:
            raise CollectorError("MD08_C2_APPROVAL_MISMATCH")
        return window

    def _assert_pre_persist_state_locked(
        self,
        *,
        key: str,
        bound: BoundPilotInstrument,
        window: CalendarWindow,
        attempt_id: str,
        job_id: str,
    ) -> None:
        """Require progress ``hold_lock`` already held (no nested hold_lock).

        Re-checks RUNNING / approval / attempt / window / REQUEST_ATTEMPTED /
        cancel under the caller's held lock. Nested ``hold_lock()`` is forbidden
        (``MD08_PROGRESS_LOCK_REENTRY``); nested ``_with_lock`` is OK.
        """
        self._ctrl.require_lock_owner()
        # Fail closed if caller forgot to hold — nested hold_lock would REENTRY.
        if getattr(self._store, "_held_lock_fd", None) is None:
            raise CollectorError("MD08_C2_PROGRESS_HOLD_LOCK_REQUIRED")
        if self._restricted_ci:
            from app.md08_c5f2d3_protocol import require_fixture, require_time
            require_fixture()
            require_time(self._restricted_deadline)
        state = self._store.load_state()
        job = state.job
        if job.job_id != job_id:
            raise CollectorError("MD08_C2_JOB_IDENTITY_MISMATCH")
        if job.state != "RUNNING":
            raise CollectorError("MD08_C2_JOB_NOT_RUNNING")
        if job.approval_id != self._approval.approval_id:
            raise CollectorError("MD08_C2_APPROVAL_MISMATCH")
        if job.approval_scope != self._approval.scope:
            raise CollectorError("MD08_C2_APPROVAL_SCOPE_MISMATCH")
        if key not in state.instruments:
            raise CollectorError("MD08_C2_INSTRUMENT_KEY_MISMATCH")
        progress = state.instruments[key]
        if progress.state != "RUNNING":
            raise CollectorError("MD08_C2_INSTRUMENT_NOT_RUNNING")
        if progress.current_attempt_id != attempt_id:
            raise CollectorError("MD08_C2_ATTEMPT_IDENTITY_MISMATCH")
        if progress.http_intent_phase != "REQUEST_ATTEMPTED":
            raise CollectorError("MD08_C2_HTTP_PHASE_REQUIRED")
        if progress.http_intent_attempt_id != attempt_id:
            raise CollectorError("MD08_C2_ATTEMPT_IDENTITY_MISMATCH")
        if progress.next_window_index >= len(progress.windows):
            raise CollectorError("MD08_C2_NO_CURRENT_WINDOW")
        start_s, end_s = progress.windows[progress.next_window_index]
        if start_s != window.start.isoformat() or end_s != window.end.isoformat():
            raise CollectorError("MD08_C2_WINDOW_MISMATCH")
        if job.pause_reason == "MD08_CANCELLED_BY_OWNER":
            raise CollectorError("MD08_C2_CANCELLED")
        again = self._resolve_bound(key)
        if again.instrument_id != bound.instrument_id or again.identity != bound.identity:
            raise CollectorError("MD08_C2_INSTRUMENT_IDENTITY_MISMATCH")

    def collect_current_window(
        self,
        key: str,
        *,
        credentials: KisCredentials,
        transport: Transport,
        schedule_provider: ScheduleProvider,
        live_enabled: bool = False,
    ) -> WindowCollectionResult:
        """Fetch → validate → persist one current window under C1 lock ownership.

        Caller must already hold ``controller.execution_lock()`` and have
        started/resumed the job. Default ``live_enabled=False`` ⇒ zero outbound.
        Live HTTPS requires C3 ops authorization + ``Md08KisHttpsAdapter``.
        """
        self._require_enabled()
        if not live_enabled:
            raise CollectorError("MD08_C2_LIVE_DISABLED")
        live_adapter = _is_c3_live_adapter(transport) or (
            isinstance(transport, FiniteInFlightTransport)
            and _is_c3_live_adapter(transport.inner)
        )
        if live_adapter:
            require_transport_for_mode(transport, live=True)
        else:
            if ops_live_https_authorized() and self._ops_path:
                raise CollectorError("MD08_C3_LIVE_ADAPTER_REQUIRED")
            require_synthetic_transport(transport)

        if self._restricted_ci:
            from app.md08_c5f2d3_protocol import require_fixture, IsolatedWindowTlsTransport
            from app.md08_c5f2c2_restricted_db import require_ci_restricted_session
            require_fixture()
            if type(transport) is not IsolatedWindowTlsTransport:
                raise CollectorError("MD08_F2D3_TRANSPORT_REQUIRED")
            self._ctrl.require_lock_owner()
            self._restricted_deadline = transport.deadline
            self._restricted_socket_dir = transport.directory
            with self._session_factory() as session:
                require_ci_restricted_session(session, socket_directory=self._restricted_socket_dir)
        # DB identity before any HTTP.
        bound = self._resolve_bound(key)
        window = self._require_current_window_matches_plan(key, bound)
        if self._restricted_ci:
            transport.assert_window(key, window)
        bind_raw_daily_request(
            key=key, exchange_mic=bound.identity.exchange_mic, window=window,
        )

        attempt_id = self._store.current_attempt_id(key)
        job = self._store.load_job()
        if job.state != "RUNNING":
            raise CollectorError("MD08_C2_JOB_NOT_RUNNING")
        job_id = job.job_id

        # Re-check identity immediately pre-HTTP (cancel/inactive race).
        bound = self._resolve_bound(key)
        if self._restricted_ci:
            self._restricted_scope = {
                "approval_id": job.approval_id, "job_id": job_id,
                "attempt_id": attempt_id, "bound": bound, "window": window,
            }
            with self._session_factory() as session:
                self._assert_restricted_scope(session)

        finite = wrap_finite_in_flight(
            transport,
            overall_timeout_seconds=self._overall_timeout,
            connect_timeout=self._connect,
            response_timeout=self._response,
            body_timeout=self._body,
            mono_clock=self._mono,
            allow_live_adapter=live_adapter,
        )
        if finite.c2_finite_in_flight_timeout is not True:
            raise CollectorError("MD08_C2_TRANSPORT_CONTRACT")

        try:
            payload = self._ctrl.authorized_http_get(
                key=key,
                credentials=credentials,
                transport=finite,
                exchange_mic=bound.identity.exchange_mic,
                schedule_provider=schedule_provider,
                live_enabled=True,
            )
        except ExecutionSafetyError as exc:
            raise CollectorError(str(exc)) from exc
        except CollectorError:
            raise

        # Worker must already be terminated before flock release above returned.
        if isinstance(finite, FiniteInFlightTransport) and not finite.worker_terminated_after_timeout:
            # Only set False on timeout-with-zombie; default True after clean exit.
            pass

        fetched_at = self._wall()
        if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
            raise CollectorError("MD08_C2_INVALID_CLOCK")

        batch = parse_and_validate_window_batch(
            payload, identity=bound.identity, window=window, fetched_at=fetched_at,
        )
        coverage_code, coverage_verified = classify_provider_reply_coverage(
            market=bound.identity.market,
            window=window,
            returned_row_count=len(batch.bars),
        )
        if coverage_verified is not False:
            raise CollectorError("MD08_C2_COVERAGE_CLAIM_FORBIDDEN")

        # One continuous progress hold_lock: pre-persist revalidation → DB
        # commit / conflict → progress advance. Mid-path unlock forbidden.
        return self._persist_and_advance(
            key=key,
            bound=bound,
            window=window,
            batch=batch,
            coverage_code=coverage_code,
            attempt_id=attempt_id,
            job_id=job_id,
            fetched_at=fetched_at,
        )

    def _persist_and_advance(
        self,
        *,
        key: str,
        bound: BoundPilotInstrument,
        window: CalendarWindow,
        batch: DailyBarBatch,
        coverage_code: str,
        attempt_id: str,
        job_id: str,
        fetched_at: datetime,
    ) -> WindowCollectionResult:
        unverified = True
        outcome_lit: Literal[
            "STORED_AND_ADVANCED",
            "EMPTY_ADVANCED_UNVERIFIED",
            "SHORT_ADVANCED_UNVERIFIED",
            "AMBIGUOUS_ADVANCED_UNVERIFIED",
            "CONFLICT_ROLLED_BACK",
            "COVERAGE_STOP",
        ]

        self._ctrl.require_lock_owner()
        with self._store.hold_lock():
            self._assert_pre_persist_state_locked(
                key=key, bound=bound, window=window,
                attempt_id=attempt_id, job_id=job_id,
            )

            if coverage_code == "UNVERIFIED_COVERAGE_EMPTY" and self._stop_on_empty:
                stopped = self._store.mark_unverified_coverage_stop(
                    key, reason="UNVERIFIED_COVERAGE_EMPTY",
                )
                return WindowCollectionResult(
                    key=key, window=window, coverage_code=coverage_code,
                    coverage_verified=False, history_end_proven=False,
                    inserted=0, unchanged=0, counts_are_exact_first_insert=False,
                    processing_complete=False, unverified_coverage=True,
                    outcome="COVERAGE_STOP", progress=stopped,
                )

            if coverage_code == "UNVERIFIED_COVERAGE_EMPTY":
                outcome_lit = "EMPTY_ADVANCED_UNVERIFIED"
                try:
                    if self._hooks.before_commit is not None:
                        self._hooks.before_commit()
                    # Explicit empty-window contract — never silent no-op default.
                    self._empty_commit()
                    if self._hooks.after_commit_before_progress is not None:
                        self._hooks.after_commit_before_progress()
                except CollectorError:
                    raise
                except Exception as exc:
                    raise CollectorError("MD08_C2_DB_COMMIT_FAILED") from exc

                # Still under the same hold_lock — cancel race cannot interleave.
                self._assert_pre_persist_state_locked(
                    key=key, bound=bound, window=window,
                    attempt_id=attempt_id, job_id=job_id,
                )
                proof = DbCommitProof(
                    job_id=job_id,
                    instrument_key=key,
                    window_start=window.start,
                    window_end=window.end,
                    attempt_id=attempt_id,
                )
                assert proof.is_verified_database_commit is False
                try:
                    advanced = self._store.advance_after_db_commit(
                        key, proof, inserted=0, unchanged=0, unverified_coverage=True,
                    )
                except ProgressStoreError as exc:
                    raise CollectorError("MD08_C2_PROGRESS_SAVE_FAILED") from exc
                if self._hooks.after_progress is not None:
                    self._hooks.after_progress()
                if advanced.history_end_proven or advanced.coverage_verified:
                    raise CollectorError("MD08_C2_COVERAGE_CLAIM_FORBIDDEN")
                return WindowCollectionResult(
                    key=key, window=window, coverage_code=coverage_code,
                    coverage_verified=False, history_end_proven=False,
                    inserted=0, unchanged=0, counts_are_exact_first_insert=False,
                    processing_complete=advanced.processing_complete,
                    unverified_coverage=True, outcome=outcome_lit, progress=advanced,
                )

            try:
                if self._hooks.before_commit is not None:
                    self._hooks.before_commit()
                write = self._persist_batch(bound, batch, now=fetched_at)
                if self._hooks.after_commit_before_progress is not None:
                    self._hooks.after_commit_before_progress()
            except PriceBarStorageError as exc:
                if str(exc) != "PRICE_BAR_CONFLICT_NEEDS_REVIEW":
                    raise CollectorError("MD08_C2_DB_WRITE_REJECTED") from exc
                ref = ConflictFailureRef(
                    job_id=job_id,
                    instrument_key=key,
                    window_start=window.start,
                    window_end=window.end,
                    attempt_id=attempt_id,
                )
                failed = self._store.mark_conflict_failure(key, ref)
                return WindowCollectionResult(
                    key=key, window=window, coverage_code=coverage_code,
                    coverage_verified=False, history_end_proven=False,
                    inserted=0, unchanged=0, counts_are_exact_first_insert=False,
                    processing_complete=False, unverified_coverage=True,
                    outcome="CONFLICT_ROLLED_BACK", progress=failed,
                )
            except CollectorError:
                raise
            except Exception as exc:
                raise CollectorError("MD08_C2_DB_COMMIT_FAILED") from exc

            self._assert_pre_persist_state_locked(
                key=key, bound=bound, window=window,
                attempt_id=attempt_id, job_id=job_id,
            )
            proof = DbCommitProof(
                job_id=job_id,
                instrument_key=key,
                window_start=window.start,
                window_end=window.end,
                attempt_id=attempt_id,
            )
            try:
                advanced = self._store.advance_after_db_commit(
                    key, proof,
                    inserted=write.inserted,
                    unchanged=write.unchanged,
                    unverified_coverage=unverified,
                )
            except ProgressStoreError as exc:
                raise CollectorError("MD08_C2_PROGRESS_SAVE_FAILED") from exc
            if self._hooks.after_progress is not None:
                self._hooks.after_progress()

            if coverage_code == "UNVERIFIED_COVERAGE_SHORT":
                outcome_lit = "SHORT_ADVANCED_UNVERIFIED"
            elif coverage_code == "UNVERIFIED_COVERAGE_KR_ROW_CAP_AMBIGUOUS":
                outcome_lit = "AMBIGUOUS_ADVANCED_UNVERIFIED"
            else:
                outcome_lit = "STORED_AND_ADVANCED"

            if advanced.processing_complete and (
                advanced.coverage_verified or advanced.history_end_proven
            ):
                raise CollectorError("MD08_C2_COVERAGE_CLAIM_FORBIDDEN")

            return WindowCollectionResult(
                key=key, window=window, coverage_code=coverage_code,
                coverage_verified=False, history_end_proven=False,
                inserted=write.inserted, unchanged=write.unchanged,
                counts_are_exact_first_insert=False,
                processing_complete=advanced.processing_complete,
                unverified_coverage=True, outcome=outcome_lit, progress=advanced,
            )


__all__ = (
    "C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED",
    "C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED",
    "DEFAULT_BODY_TIMEOUT_SECONDS",
    "DEFAULT_CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_OVERALL_TIMEOUT_SECONDS",
    "DEFAULT_RESPONSE_TIMEOUT_SECONDS",
    "ENFORCED_TIMEOUT_KIND",
    "ENV_ALLOW_NEW_TOKEN",
    "ENV_ENABLED",
    "ENV_OPS_LIVE_HTTPS",
    "ENV_OWNER_APPROVAL_ID",
    "LIVE_HTTPS_AUTHORIZED_BY_CONSTANTS_ALONE",
    "PHASE_TIMEOUTS_ENFORCED",
    "WORKER_TERMINATION_GRACE_SECONDS",
    "BoundPilotInstrument",
    "CancellableLoopbackHttpTransport",
    "CollectorError",
    "CooperativeCancelTransport",
    "FiniteInFlightTransport",
    "Md08LongHistoryCollector",
    "PILOT_DB_IDENTITIES",
    "PILOT_EXCHANGE_MIC",
    "POLICY_VERSION",
    "WindowCollectionResult",
    "_PersistHooks",
    "assert_c2_does_not_alone_authorize_live",
    "bind_pilot_instrument",
    "live_activation_timeouts_ready",
    "ops_live_https_authorized",
    "parse_and_validate_window_batch",
    "require_synthetic_transport",
    "require_transport_for_mode",
    "revalidate_instrument_row",
    "wrap_finite_in_flight",
)
