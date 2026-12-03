"""MD08C2: long-history collector adapter + persistence (default OFF).

Builds on MD08C1 ``Md08ExecutionSafetyController``. Provides:
- Finite **in-flight** KIS transport timeouts (connect/response/body + overall)
- Pilot-only DB identity binding (005930/XKRX/KRW, AAPL/XNAS/USD) to fixed 365d plan
- Parse/validate → reference PriceBar persist → DbCommitProof / ConflictFailureRef

No CLI/ops wiring (MD08C3). No live KIS/token/ops/DB migration by merge alone.
C2 timeout alone does **not** authorize live activation — C3 process hard timeout
and real ops wiring remain required.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Callable, Literal, Mapping, Protocol
from uuid import UUID
import threading
import time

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
from app.price_quality import PriceBarQualityError, validate_reference_batch
from app.price_repository import PriceBarStorageError, PriceBarWriteResult, insert_reference_daily_batch

POLICY_VERSION = "MD08C2_COLLECTOR_V1"

# C2 delivers finite in-flight transport timeout. C1 pre-call check alone is NOT enough.
C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED = True
# C3 process hard timeout still required before any live MiniPC activation.
C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED = False

DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_RESPONSE_TIMEOUT_SECONDS = 10.0
DEFAULT_BODY_TIMEOUT_SECONDS = 10.0
DEFAULT_OVERALL_TIMEOUT_SECONDS = DEFAULT_TRANSPORT_TIMEOUT_SECONDS  # 15.0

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


class SessionFactory(Protocol):
    def __call__(self) -> Session: ...


class InstrumentResolver(Protocol):
    def __call__(self, key: str) -> BoundPilotInstrument: ...


class PersistBatch(Protocol):
    """Caller-owned persist. Must commit on success; raise PriceBarStorageError on conflict."""

    def __call__(
        self,
        bound: BoundPilotInstrument,
        batch: DailyBarBatch,
        *,
        now: datetime,
    ) -> PriceBarWriteResult: ...


class EmptyCommit(Protocol):
    """Commit an empty unit of work for empty-window advance proofs."""

    def __call__(self) -> None: ...


def live_activation_timeouts_ready() -> bool:
    """True only when C2 in-flight + C3 process hard timeouts are both implemented."""
    return (
        C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED
        and C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED
        and LIVE_ACTIVATION_REQUIRES_C2_C3_TIMEOUTS
        and C3_PROCESS_HARD_TIMEOUT_REQUIRED
    )


def assert_c2_does_not_alone_authorize_live() -> None:
    if C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED and not C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED:
        return  # expected: C2 alone insufficient
    if live_activation_timeouts_ready():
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


class FiniteInFlightTransport:
    """Real in-flight finite timeout — NOT the C1 pre-call-only deadline check.

    Enforces connect / response / body phase caps and an overall monotonic
    deadline **during** the transport call (worker join). Starting before the
    deadline but exceeding it mid-call raises ``MD08_C2_TRANSPORT_TIMEOUT``.

    C1 ``_TimeoutTransport`` alone must never be treated as this gate PASS.
    """

    c2_finite_in_flight_timeout: Literal[True] = True
    c1_precall_only_insufficient: Literal[True] = True

    def __init__(
        self,
        inner: Transport,
        *,
        overall_deadline_mono: float,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        response_timeout: float = DEFAULT_RESPONSE_TIMEOUT_SECONDS,
        body_timeout: float = DEFAULT_BODY_TIMEOUT_SECONDS,
        mono_clock: Callable[[], float] = time.monotonic,
    ):
        for name, value in (
            ("connect", connect_timeout),
            ("response", response_timeout),
            ("body", body_timeout),
            ("deadline", overall_deadline_mono),
        ):
            if type(value) not in (int, float) or value != value:
                raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT_INVALID")
            if value == float("inf") or value == float("-inf"):
                raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT_INVALID")
        if connect_timeout <= 0 or response_timeout <= 0 or body_timeout <= 0:
            raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT_INVALID")
        self._inner = inner
        self._deadline = float(overall_deadline_mono)
        self._connect = float(connect_timeout)
        self._response = float(response_timeout)
        self._body = float(body_timeout)
        self._mono = mono_clock
        # Expose phase caps for tests / ops introspection (counts only).
        self.phase_timeouts = {
            "connect": self._connect,
            "response": self._response,
            "body": self._body,
        }

    @property
    def remaining_seconds(self) -> float:
        return self._deadline - self._mono()

    def __call__(self, method, path, headers, params=None, body=None):
        remaining = self.remaining_seconds
        if remaining <= 0:
            raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT")
        # Overall deadline bounds every phase; never exceed remaining wall.
        phase_cap = min(self._connect, self._response, self._body, remaining)
        if phase_cap <= 0:
            raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT")

        # Propagate socket-level timeout to urllib-style transports when present.
        if isinstance(self._inner, KisHttpsTransport):
            # Rebuild with capped timeout — KisHttpsTransport validates 1..15.
            capped = max(1.0, min(15.0, phase_cap))
            inner: Transport = KisHttpsTransport(timeout=capped)
        else:
            inner = self._inner

        box: dict[str, object] = {}

        def worker() -> None:
            try:
                box["result"] = inner(method, path, headers, params=params, body=body)
            except Exception as exc:  # noqa: BLE001 — re-raised on join side
                box["error"] = exc

        thread = threading.Thread(target=worker, name="md08c2-transport", daemon=True)
        thread.start()
        thread.join(timeout=remaining)
        if thread.is_alive():
            # In-flight overrun: do not wait forever. Worker is daemon.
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
) -> FiniteInFlightTransport:
    if type(overall_timeout_seconds) not in (int, float) or overall_timeout_seconds <= 0:
        raise CollectorError("MD08_C2_TRANSPORT_TIMEOUT_INVALID")
    deadline = mono_clock() + float(overall_timeout_seconds)
    return FiniteInFlightTransport(
        inner,
        overall_deadline_mono=deadline,
        connect_timeout=connect_timeout,
        response_timeout=response_timeout,
        body_timeout=body_timeout,
        mono_clock=mono_clock,
    )


def parse_and_validate_window_batch(
    payload: Mapping[str, object],
    *,
    identity: InstrumentIdentity,
    window: CalendarWindow,
    fetched_at: datetime,
) -> DailyBarBatch:
    """Normalize KR/US OHLCV; forbid storing US BYMD rows outside the window.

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
    # Always filter to the planned window (US BYMD may return older rows).
    in_window = tuple(
        bar for bar in batch.bars if window.start <= bar.session_date <= window.end
    )
    out_of_window = len(batch.bars) - len(in_window)
    if identity.market == "US" and out_of_window > 0:
        # Forbidden to store US rows outside the current window.
        filtered = DailyBarBatch(instrument=identity, bars=in_window)
    elif out_of_window > 0:
        # KR responses should already be within FID date range; reject extras.
        raise CollectorError("MD08_C2_DATE_OUT_OF_WINDOW")
    else:
        filtered = batch
    # Reject any residual outside window (defense in depth).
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


class Md08LongHistoryCollector:
    """Default-OFF long-history engine on top of the C1 controller.

    CLI / systemd / Compose activation is deferred to MD08C3.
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
    ):
        validate_pilot_approval(approval)
        self._ctrl = controller
        self._store = progress_store
        self._resolve = resolve_instrument
        self._approval = approval
        self._session_factory = session_factory
        if persist_batch is not None:
            self._persist_batch = persist_batch
        elif session_factory is not None:
            self._persist_batch = self._default_persist
        else:
            raise CollectorError("MD08_C2_PERSIST_REQUIRED")
        if empty_commit is not None:
            self._empty_commit = empty_commit
        elif session_factory is not None:
            self._empty_commit = self._default_empty_commit
        else:
            self._empty_commit = lambda: None
        if enabled is None:
            import os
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
        assert C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED is False
        assert_c2_does_not_alone_authorize_live()

    def _default_persist(
        self, bound: BoundPilotInstrument, batch: DailyBarBatch, *, now: datetime,
    ) -> PriceBarWriteResult:
        if self._session_factory is None:
            raise CollectorError("MD08_C2_PERSIST_REQUIRED")
        session = self._session_factory()
        try:
            with session.begin():
                return insert_reference_daily_batch(
                    session, bound.instrument_id, batch, now=now, allow_write=True,
                )
        finally:
            session.close()

    def _default_empty_commit(self) -> None:
        if self._session_factory is None:
            return
        session = self._session_factory()
        try:
            with session.begin():
                pass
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
        """C2 alone never authorizes live; needs C3 + ops wiring."""
        return False

    def _require_enabled(self) -> None:
        if not self._enabled:
            raise CollectorError("MD08_C2_DISABLED")

    def _require_current_window_matches_plan(self, key: str, bound: BoundPilotInstrument) -> CalendarWindow:
        window = self._store.current_window(key)
        if window is None:
            raise CollectorError("MD08_C2_NO_CURRENT_WINDOW")
        progress = self._store.load_progress(key)
        if progress.instrument_key != bound.key:
            raise CollectorError("MD08_C2_INSTRUMENT_KEY_MISMATCH")
        # Fixed 365d plan: windows come from create_job revalidation; reject drift.
        if bound.target_span_days != 365:
            raise CollectorError("MD08_C2_SPAN_NOT_FIXED_365D")
        job = self._store.load_job()
        if job.target_depth != "1Y" or job.approval_scope != "PILOT_1Y_005930_AAPL":
            raise CollectorError("MD08_C2_APPROVAL_SCOPE_MISMATCH")
        if job.approval_id != self._approval.approval_id:
            raise CollectorError("MD08_C2_APPROVAL_MISMATCH")
        return window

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
        """
        self._require_enabled()
        if not live_enabled:
            raise CollectorError("MD08_C2_LIVE_DISABLED")
        # Even with synthetic live_enabled, document that ops live needs C3.
        if live_activation_timeouts_ready():
            # Should not happen until C3 lands; fail closed if flags drift.
            raise CollectorError("MD08_C2_LIVE_GATE_UNEXPECTED")

        bound = self._resolve(key)
        if bound.key != key:
            raise CollectorError("MD08_C2_INSTRUMENT_KEY_MISMATCH")
        expected = PILOT_DB_IDENTITIES.get(key)
        if expected is None or bound.identity != expected:
            raise CollectorError("MD08_C2_INSTRUMENT_IDENTITY_MISMATCH")

        window = self._require_current_window_matches_plan(key, bound)
        # Sanity: bind_raw_daily_request uses the same exchange MIC.
        bind_raw_daily_request(
            key=key, exchange_mic=bound.identity.exchange_mic, window=window,
        )

        attempt_id = self._store.current_attempt_id(key)
        job = self._store.load_job()
        job_id = job.job_id

        finite = wrap_finite_in_flight(
            transport,
            overall_timeout_seconds=self._overall_timeout,
            connect_timeout=self._connect,
            response_timeout=self._response,
            body_timeout=self._body,
            mono_clock=self._mono,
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

        # Re-validate attempt/window/job identity before any DB write.
        progress = self._store.load_progress(key)
        if progress.current_attempt_id != attempt_id:
            raise CollectorError("MD08_C2_ATTEMPT_IDENTITY_MISMATCH")
        cur = self._store.current_window(key)
        if cur is None or cur.start != window.start or cur.end != window.end:
            raise CollectorError("MD08_C2_WINDOW_MISMATCH")
        if self._store.load_job().job_id != job_id:
            raise CollectorError("MD08_C2_JOB_IDENTITY_MISMATCH")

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
        # Even "full weekday" replies never prove coverage (planner contract).
        unverified = True
        outcome_lit: Literal[
            "STORED_AND_ADVANCED",
            "EMPTY_ADVANCED_UNVERIFIED",
            "SHORT_ADVANCED_UNVERIFIED",
            "AMBIGUOUS_ADVANCED_UNVERIFIED",
            "CONFLICT_ROLLED_BACK",
            "COVERAGE_STOP",
        ]

        if coverage_code == "UNVERIFIED_COVERAGE_EMPTY":
            outcome_lit = "EMPTY_ADVANCED_UNVERIFIED"
            try:
                if self._hooks.before_commit is not None:
                    self._hooks.before_commit()
                self._empty_commit()
                if self._hooks.after_commit_before_progress is not None:
                    self._hooks.after_commit_before_progress()
            except CollectorError:
                raise
            except Exception as exc:
                raise CollectorError("MD08_C2_DB_COMMIT_FAILED") from exc

            proof = DbCommitProof(
                job_id=job_id,
                instrument_key=key,
                window_start=window.start,
                window_end=window.end,
                attempt_id=attempt_id,
            )
            try:
                advanced = self._store.advance_after_db_commit(
                    key, proof, inserted=0, unchanged=0, unverified_coverage=True,
                )
            except ProgressStoreError as exc:
                raise CollectorError("MD08_C2_PROGRESS_SAVE_FAILED") from exc
            if self._hooks.after_progress is not None:
                self._hooks.after_progress()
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
            # PersistBatch must have rolled back before raising conflict.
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


# Re-export env names for tests / docs.
__all__ = (
    "C2_FINITE_TRANSPORT_TIMEOUT_IMPLEMENTED",
    "C3_PROCESS_HARD_TIMEOUT_IMPLEMENTED",
    "DEFAULT_BODY_TIMEOUT_SECONDS",
    "DEFAULT_CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_OVERALL_TIMEOUT_SECONDS",
    "DEFAULT_RESPONSE_TIMEOUT_SECONDS",
    "ENV_ALLOW_NEW_TOKEN",
    "ENV_ENABLED",
    "BoundPilotInstrument",
    "CollectorError",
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
    "parse_and_validate_window_batch",
    "wrap_finite_in_flight",
)
