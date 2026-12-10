"""MD06 reference-only daily collector. One-shot CLI; no API/startup hook.

Requires explicit operator enablement, migrated PostgreSQL, and the SAME
private KIS state mount as manual MD05. No automatic retry, orders or signals.

MD06D: inspect token readiness BEFORE durable attempt-marker reservation.
When only the 24h issue gap blocks, allow one unlocked in-window defer up to
MAX_DEFER_SECONDS, then re-check under the collector lock before marking.
"""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import os
from pathlib import Path
import stat
import time
from typing import Callable
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_engine
from app.kis_readonly import KisCredentials, KisReadOnlyDailyProvider, KisReadOnlyError
from app.kis_shared_state import (
    KisSharedState, TokenReadiness,
    TOKEN_USABLE, TOKEN_ISSUABLE, TOKEN_ISSUE_GAP_ACTIVE,
)
from app.market_data import DailyBarBatch, InstrumentIdentity, MarketDataContractError
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_models import PriceBar
from app.price_repository import insert_reference_daily_batch, PriceBarStorageError
from app.price_quality import validate_reference_batch, PriceBarQualityError
from app.price_conflict_repository import (
    LedgerResult, store_conflict_batch, require as require_conflict_ci,
    REVISION as CONFLICT_REVISION,
)
from app.price_conflict_models import PRICE_CONFLICT, PRICE_RESOLUTION
from app import md06_release_admission as admission

MAX_TARGETS = 15
AUTO_REQUEST_CAP = 40
LOOKBACK_DAYS = 89  # 90 calendar days inclusive; not guaranteed provider coverage
# Single unlocked wait bound. Budget vs host TimeoutStartSec=20min:
#   MAX_DEFER (600) + 14×2s pacing (28) + 15×(quote+DB) headroom ≲ 15min;
# wrapper uses an inner 19min kill so container work stops before systemd.
MAX_DEFER_SECONDS = 600
ZONES = {"KR": "Asia/Seoul", "US": "America/New_York"}
SCHEMA_REVISIONS = {"20261120_pricebar01", "20261123_quality01", "20261123_quality02", CONFLICT_REVISION}
CONFLICT_LEDGER_ENABLED_FLAG = "FOLIOSENTRY_MD06_CONFLICT_LEDGER_ENABLED"
# Release mode requires separately approved admission, not an environment flag alone.
READY_CODES = frozenset({TOKEN_USABLE, TOKEN_ISSUABLE})


class CollectionError(RuntimeError):
    """Static failure code."""


# Only locally defined labels cross the CLI/log boundary. Never stringify an
# exception, inspect its cause/response, or emit dynamic type names.
_TOKEN_CODES = frozenset({
    "KIS_SHARED_TOKEN_MISSING_ISSUE_DENIED", "KIS_SHARED_TOKEN_ISSUE_TOO_SOON",
    "KIS_SHARED_TOKEN_REPLY_INVALID", "KIS_SHARED_TOKEN_REQUEST_FAILED",
    "KIS_TOKEN_REFRESH_TOO_SOON", "KIS_TOKEN_RESPONSE_INVALID",
})
_LIMIT_CODES = frozenset({
    "KIS_SHARED_DAILY_CAP", "KIS_SHARED_QUOTE_RATE_LIMIT",
    "KIS_PROCESS_REQUEST_CAP", "KIS_RATE_LIMIT",
})


def failure_reason(exc):
    code = exc.args[0] if len(exc.args) == 1 and type(exc.args[0]) is str else None
    if isinstance(exc, KisReadOnlyError):
        if code in _TOKEN_CODES:
            return "TOKEN"
        if code in _LIMIT_CODES:
            return "RATE_LIMIT"
        return "KIS_ERROR"
    if isinstance(exc, MarketDataContractError):
        return "DATA_CONTRACT"
    if isinstance(exc, PriceBarQualityError):
        return "QUALITY"
    if isinstance(exc, PriceBarStorageError):
        return "PRICE_CONFLICT" if code == "PRICE_BAR_CONFLICT_NEEDS_REVIEW" else "STORAGE"
    if isinstance(exc, SQLAlchemyError):
        return "DB_ERROR"
    if isinstance(exc, CollectionError):
        return "COLLECTION_GUARD"
    return "UNKNOWN"


@dataclass(frozen=True)
class Target:
    instrument_id: UUID
    identity: InstrumentIdentity


def collection_window(market: str, now: datetime):
    """Tue-Sat local 06:00-12:00: retrieve only PRIOR local session dates.

    Weekday window is a scheduling heuristic, NOT exchange-calendar evidence.
    Monday/Sunday skipped; holidays can return older or empty reference bars.
    """
    if market not in ZONES or not isinstance(now, datetime) or now.utcoffset() is None:
        raise CollectionError("MD06_INVALID_CLOCK_OR_MARKET")
    local = now.astimezone(ZoneInfo(ZONES[market]))
    if local.weekday() not in (1, 2, 3, 4, 5) or not 6 <= local.hour < 12:
        return None
    end = local.date() - timedelta(days=1)
    return local.date(), end - timedelta(days=LOOKBACK_DAYS), end


def window_end_instant(market: str, local_day):
    """Exclusive local noon bound for the collection scheduling window."""
    if market not in ZONES:
        raise CollectionError("MD06_INVALID_MARKET")
    return datetime(local_day.year, local_day.month, local_day.day, 12, 0, 0,
                    tzinfo=ZoneInfo(ZONES[market]))


def _private(info, kind, mode):
    return kind(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode


def _map_not_ready(readiness: TokenReadiness) -> str:
    if readiness.code == TOKEN_ISSUE_GAP_ACTIVE:
        return "TOKEN_NOT_READY_GAP"
    return "TOKEN_NOT_READY_DENIED"


def resolve_token_readiness(
    inspect: Callable[[], TokenReadiness],
    *,
    market: str,
    window,
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    max_defer_seconds: int = MAX_DEFER_SECONDS,
) -> str | None:
    """Return None when ready to reserve; otherwise a TOKEN_NOT_READY_* status.

    At most one unlocked sleep. Auth/state/cap denials are never deferred.
    Does not create attempt markers and must not hold the collector lock.
    """
    if type(max_defer_seconds) is not int or not 0 < max_defer_seconds <= 3600:
        raise CollectionError("MD06_INVALID_MAX_DEFER")
    day, _, _ = window
    readiness = inspect()
    if readiness.code in READY_CODES:
        return None
    if readiness.code != TOKEN_ISSUE_GAP_ACTIVE or readiness.gap_ends_at is None:
        return _map_not_ready(readiness)
    now = clock()
    now_ts = now.timestamp()
    defer_deadline = min(window_end_instant(market, day).timestamp(),
                         now_ts + max_defer_seconds)
    if readiness.gap_ends_at > defer_deadline:
        return "TOKEN_NOT_READY_GAP"
    delay = readiness.gap_ends_at - now_ts
    if delay > 0:
        sleep(delay)
    if collection_window(market, clock()) != window:
        return "TOKEN_NOT_READY_DENIED"
    readiness = inspect()
    if readiness.code in READY_CODES:
        return None
    return _map_not_ready(readiness)


@contextmanager
def reserve_run(directory: Path, market: str, day, *, before_marker=None):
    """Serialize collectors and persist one attempt per market/local date.

    Marker precedes network I/O, survives process failure; never removed or
    retried automatically. Optional before_marker runs after the collector
    lock is held and may abort without creating a marker (TOCTOU re-check).
    Different markets share a collector lock; KIS gate independently
    coordinates every HTTP request with manual MD05.
    """
    if not directory.is_absolute() or not _private(directory.lstat(), stat.S_ISDIR, 0o700):
        raise CollectionError("MD06_STATE_DIRECTORY_UNSAFE")
    if market not in ZONES:
        raise CollectionError("MD06_INVALID_MARKET")
    lock = os.open(directory / "md06-collector.lock",
                   os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if not _private(os.fstat(lock), stat.S_ISREG, 0o600):
            raise CollectionError("MD06_LOCK_UNSAFE")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        if before_marker is not None:
            gate = before_marker()
            if gate is not None:
                yield gate
                return
        marker = directory / f"md06-{market}-{day.isoformat()}.attempted"
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            if not _private(marker.lstat(), stat.S_ISREG, 0o600):
                raise CollectionError("MD06_MARKER_UNSAFE")
            yield False
            return
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"ATTEMPT_RESERVED\n")
            stream.flush()
            os.fsync(stream.fileno())
        dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
        yield True
    finally:
        os.close(lock)


def load_targets(engine, market: str, *, conflict_mode: bool = False) -> tuple[Target, ...]:
    with Session(engine) as db:
        # Fail before credentials/network if the production schema is not ready.
        revisions = db.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
        if len(revisions) != 1 or revisions[0] not in SCHEMA_REVISIONS:
            raise CollectionError("MD06_STORAGE_SCHEMA_NOT_READY")
        if conflict_mode and revisions != [CONFLICT_REVISION]:
            raise CollectionError("MD06_CONFLICT_SCHEMA_NOT_READY")
        if conflict_mode:
            require_conflict_ci(db, True)  # exact CI or operator-admitted release before provider/marker
        db.execute(select(PriceBar.id).limit(0))
        if revisions == [CONFLICT_REVISION]:
            # A revision stamp alone is insufficient; verify table availability.
            db.execute(select(PRICE_CONFLICT).limit(0))
            db.execute(select(PRICE_RESOLUTION).limit(0))
        rows = db.scalars(select(Instrument)
            .join(TrackedInstrument, TrackedInstrument.instrument_id == Instrument.id)
            .where(Instrument.active.is_(True), Instrument.market == market)
            .order_by(Instrument.id).limit(MAX_TARGETS + 1)).all()
        if len(rows) > MAX_TARGETS:
            raise CollectionError("MD06_MARKET_TARGET_LIMIT")
        return tuple(Target(row.id, InstrumentIdentity(
            row.market, row.exchange_mic, row.normalized_symbol, row.currency,
        )) for row in rows)


def store_batch(engine, target: Target, batch: DailyBarBatch, now: datetime, *,
                conflict_mode: bool = False):
    # Network is finished before opening this short write transaction.
    with Session(engine) as db, db.begin():
        tracked = db.scalars(select(TrackedInstrument)
            .where(TrackedInstrument.instrument_id == target.instrument_id)
            .with_for_update()).one_or_none()
        if tracked is None:
            raise CollectionError("MD06_TARGET_REMOVED")
        row = db.scalars(select(Instrument).where(Instrument.id == target.instrument_id)
                         .with_for_update()).one_or_none()
        if row is None or not row.active:
            raise CollectionError("MD06_TARGET_INACTIVE")
        if conflict_mode:
            # Repository rechecks exact CI or admitted collection scope.
            # Transaction commits both normal rows and ledger, or neither.
            return store_conflict_batch(db, target.instrument_id, batch,
                                        now=now, allow_write=True)
        return insert_reference_daily_batch(db, target.instrument_id, batch,
                                            now=now, allow_write=True)


def run_collection(market, *, clock, list_targets, provider_factory, store,
                   state_dir, sleep=time.sleep, token_readiness=None,
                   max_defer_seconds=MAX_DEFER_SECONDS, on_failure=None,
                   conflict_mode: bool = False):
    """Legacy 5-tuple, opt-in ledger mode adds committed conflict count.

    Count observed conflict rows (including exact duplicate ledger pairs), not
    newly created records or outstanding reviews. Fatal errors stop requests;
    counts cover only successfully committed earlier targets.
    """
    conflicts = 0

    def receipt(status, attempts=0, inserted=0, unchanged=0, empty=0):
        result = (status, attempts, inserted, unchanged, empty)
        return (*result, conflicts) if conflict_mode else result
    window = collection_window(market, clock())
    if window is None:
        return receipt("OUTSIDE_WINDOW")
    day, start, end = window
    targets = tuple(list_targets(market))
    if len(targets) > MAX_TARGETS or len({t.instrument_id for t in targets}) != len(targets):
        raise CollectionError("MD06_TARGET_LIMIT_OR_DUPLICATE")
    if any(t.identity.market != market for t in targets):
        raise CollectionError("MD06_TARGET_MARKET_MISMATCH")
    if not targets:
        return receipt("NO_TARGETS")
    if token_readiness is not None:
        blocked = resolve_token_readiness(
            token_readiness, market=market, window=window, clock=clock,
            sleep=sleep, max_defer_seconds=max_defer_seconds,
        )
        if blocked is not None:
            return receipt(blocked)

    def before_marker():
        # Noon and other window edges: fail closed without burning the day.
        if collection_window(market, clock()) != window:
            return "TOKEN_NOT_READY_DENIED"
        if token_readiness is None:
            return None
        readiness = token_readiness()
        if readiness.code in READY_CODES:
            return None
        return _map_not_ready(readiness)

    with reserve_run(state_dir, market, day, before_marker=before_marker) as reserved:
        if reserved is False:
            return receipt("ALREADY_ATTEMPTED_OR_BUSY")
        if reserved is not True:
            return receipt(reserved)
        attempts = inserted = unchanged = empty = 0
        stage = "PROVIDER_INIT"
        try:
            provider = provider_factory()
            for target in targets:
                stage = "WINDOW"
                if attempts:
                    sleep(2.0)
                if collection_window(market, clock()) != window:
                    raise CollectionError("MD06_WINDOW_CHANGED")
                attempts += 1
                stage = "FETCH"
                batch = provider.fetch_daily(target.identity, start, end, "RAW")
                stage = "BATCH_CONTRACT"
                if not isinstance(batch, DailyBarBatch) or batch.instrument != target.identity:
                    raise CollectionError("MD06_BATCH_IDENTITY_MISMATCH")
                if any(not start <= bar.session_date <= end for bar in batch.bars):
                    raise CollectionError("MD06_BATCH_DATE_OUT_OF_WINDOW")
                stage = "QUALITY"
                now = clock()
                validate_reference_batch(batch, now=now)
                if not batch.bars:
                    empty += 1
                    continue
                stage = "STORE"
                result = store(target, batch, now)
                if conflict_mode:
                    if not isinstance(result, LedgerResult):
                        raise CollectionError("MD06_LEDGER_RESULT_REQUIRED")
                    stored = result.storage
                    count = len(stored.conflicts)
                    totals = (stored.inserted, stored.unchanged,
                              result.created_conflicts, result.existing_conflicts)
                    if (any(type(n) is not int or n < 0 for n in totals)
                            or sum(totals[2:]) != count
                            or len(result.conflict_ids) != count
                            or sum(totals[:2]) + count != len(batch.bars)):
                        raise CollectionError("MD06_LEDGER_RESULT_INVALID")
                    inserted += stored.inserted
                    unchanged += stored.unchanged
                    conflicts += count
                else:
                    inserted += result.inserted
                    unchanged += result.unchanged
        except Exception as exc:
            # Diagnostics are optional and cannot alter the fail-closed result.
            if on_failure is not None:
                try:
                    on_failure(stage, failure_reason(exc))
                except Exception:
                    pass
            return receipt("STOPPED_ON_ERROR", attempts, inserted, unchanged, empty)
        return receipt("COMPLETE_WITH_CONFLICTS" if conflicts else "COMPLETE",
                       attempts, inserted, unchanged, empty)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", required=True, choices=tuple(ZONES))
    parser.add_argument("--confirm-reference-collection", action="store_true")
    args = parser.parse_args(argv)
    if not args.confirm_reference_collection or any(os.getenv(flag) != "yes" for flag in (
        "FOLIOSENTRY_MD06_AUTO_COLLECT_ENABLED", "FOLIOSENTRY_MD06_STORAGE_ENABLED",
    )):
        print("MD06_COLLECTION_DISABLED")
        return 2
    conflict_mode = os.getenv(CONFLICT_LEDGER_ENABLED_FLAG) == "yes"
    if conflict_mode and not admission.configured("collection"):
        print("MD06_CONFLICT_LEDGER_ACTIVATION_REQUIRED")
        return 2
    clock = lambda: datetime.now(timezone.utc)
    try:
        if collection_window(args.market, clock()) is None:
            print("MD06_STATUS=OUTSIDE_WINDOW")
            return 0
        engine = get_engine()
        if conflict_mode:
            with Session(engine) as db:
                require_conflict_ci(db, True)
        state_dir = Path(os.getenv("FOLIOSENTRY_KIS_SHARED_STATE_DIR", ""))
        allow_new_token = os.getenv("FOLIOSENTRY_MD06_NEW_TOKEN_ISSUE_ALLOWED") == "yes"
        # Credentials and readiness happen before marker reservation.
        creds = KisCredentials.from_private_files(
            os.getenv("FOLIOSENTRY_KIS_APPKEY_FILE", ""),
            os.getenv("FOLIOSENTRY_KIS_APPSECRET_FILE", ""),
        )
        shared = KisSharedState(state_dir, request_cap=AUTO_REQUEST_CAP)

        def token_readiness():
            return shared.inspect_token_readiness(creds, allow_new_token=allow_new_token)

        def provider_factory():
            if conflict_mode and not admission.configured("collection"):
                raise CollectionError("MD06_RELEASE_ADMISSION_REQUIRED")
            provider = KisReadOnlyDailyProvider(
                creds, live_enabled=True, shared_state=shared,
                allow_shared_token_issue=allow_new_token,
            )
            if not conflict_mode:
                return provider

            class AdmittedProvider:
                def fetch_daily(self, *args):
                    if not admission.configured("collection"):
                        raise CollectionError("MD06_RELEASE_ADMISSION_REQUIRED")
                    return provider.fetch_daily(*args)

            return AdmittedProvider()
        failures = []
        result = run_collection(
            args.market, clock=clock,
            list_targets=lambda market: load_targets(engine, market, conflict_mode=conflict_mode),
            provider_factory=provider_factory,
            store=lambda t,b,n: store_batch(engine,t,b,n, conflict_mode=conflict_mode),
            state_dir=state_dir, token_readiness=token_readiness,
            on_failure=lambda stage, reason: failures.append((stage, reason)),
            conflict_mode=conflict_mode,
        )
        status, attempts, inserted, unchanged, empty = result[:5]
        line = f"MD06_STATUS={status} ATTEMPTS={attempts} INSERTED={inserted} UNCHANGED={unchanged} EMPTY={empty}"
        if conflict_mode:
            line += f" CONFLICTS={result[5]}"
        print(line)
        if (status == "STOPPED_ON_ERROR" and failures
                and os.getenv("FOLIOSENTRY_MD06_SAFE_DIAGNOSTICS") == "yes"):
            stage, reason = failures[0]
            print(f"MD06_FAILURE_STAGE={stage} MD06_FAILURE_REASON={reason}")
        return 1 if status == "STOPPED_ON_ERROR" else 0
    except Exception:
        print("MD06_PREFLIGHT_OR_STATE_FAILED")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
