"""MD06 synthetic collector tests; no actual credentials, DB or KIS calls."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from threading import Event, Thread
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.kis_shared_state import (
    TokenReadiness, TOKEN_USABLE, TOKEN_ISSUABLE, TOKEN_ISSUE_GAP_ACTIVE,
    TOKEN_ISSUE_DENIED, MIN_TOKEN_ISSUE_GAP,
)
from app.market_data import InstrumentIdentity, DailyBarCandidate, DailyBarBatch, MarketDataContractError
from app.kis_readonly import KisReadOnlyError
from app.price_repository import PriceBarStorageError
from sqlalchemy.exc import SQLAlchemyError
from app.md06_daily_collector import (
    Target, collection_window, reserve_run, run_collection, main,
    CollectionError, MAX_TARGETS, MAX_DEFER_SECONDS, resolve_token_readiness,
)
from app.price_quality import (
    validate_reference_batch, validate_batch, PriceBarQualityError,
)

NOW = datetime(2026, 11, 24, 0, tzinfo=timezone.utc)
KR = InstrumentIdentity("KR", "XKRX", "000001", "KRW")
# Ops race: prior KR issue vs next-day KR timer (fixed Asia/Seoul clocks).
OPS_ISSUE = datetime(2026, 12, 1, 7, 0, 1, 854000, tzinfo=ZoneInfo("Asia/Seoul"))
OPS_RUN = datetime(2026, 12, 2, 7, 0, 1, 761000, tzinfo=ZoneInfo("Asia/Seoul"))


def batch(identity=KR, day=date(2026, 11, 23)):
    return DailyBarBatch(identity, (DailyBarCandidate(
        session_date=day, open=Decimal("100"), high=Decimal("110"),
        low=Decimal("90"), close=Decimal("105"), volume=123,
        price_basis="RAW", source="KIS", fetched_at=NOW,
    ),))


def batch_at(day, fetched_at):
    return DailyBarBatch(KR, (DailyBarCandidate(
        session_date=day, open=Decimal("100"), high=Decimal("110"),
        low=Decimal("90"), close=Decimal("105"), volume=123,
        price_basis="RAW", source="KIS", fetched_at=fetched_at,
    ),))


class ControllableClock:
    def __init__(self, value: datetime):
        self.value = value

    def __call__(self):
        return self.value

    def set(self, value: datetime):
        self.value = value

    def advance(self, seconds: float):
        self.value = self.value + timedelta(seconds=seconds)


def test_prior_market_dates_and_dst():
    assert collection_window("KR", NOW) == (
        date(2026, 11, 24), date(2026, 8, 26), date(2026, 11, 23))
    assert collection_window("US", NOW) is None
    for instant in (datetime(2026, 11, 24, 12, tzinfo=timezone.utc),
                    datetime(2026, 7, 14, 11, tzinfo=timezone.utc)):
        assert collection_window("US", instant)[2] == instant.date().replace(day=instant.day-1)
    assert collection_window("KR", datetime(2026, 11, 23, 0, tzinfo=timezone.utc)) is None
    assert collection_window("KR", datetime(2026, 11, 28, 0, tzinfo=timezone.utc))[2] == date(2026, 11, 27)
    with pytest.raises(CollectionError):
        collection_window("KR", datetime(2026, 11, 24))


def test_reference_history_not_attested_or_final():
    candidate = batch()
    with pytest.raises(PriceBarQualityError, match="CALENDAR_UNVERIFIED"):
        validate_batch(candidate, now=NOW)
    stored = validate_reference_batch(candidate, now=NOW)[0]
    assert stored.quality_status == "PARTIAL" and not stored.is_final
    assert stored.source_observed_at is None


@pytest.mark.parametrize("changes", [
    {"session_date": date(2026, 11, 24)},
    {"session_date": date(2026, 11, 22)},
    {"price_basis": "ADJUSTED"}, {"is_final": True},
    {"low": Decimal("200")}, {"volume": -1},
])
def test_invalid_reference_rejected(changes):
    b = batch()
    with pytest.raises(PriceBarQualityError):
        validate_reference_batch(replace(b, bars=(replace(b.bars[0], **changes),)), now=NOW)


def test_runner_success_and_no_repeat(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    targets = tuple(Target(uuid4(), KR) for _ in range(2))
    calls, pauses = [], []
    def fetch(identity, start, end, basis):
        assert identity == KR and end == date(2026, 11, 23) and basis == "RAW"
        calls.append(identity)
        return batch()
    args = dict(clock=lambda: NOW, list_targets=lambda m: targets,
                provider_factory=lambda: SimpleNamespace(fetch_daily=fetch),
                store=lambda t,b,n: SimpleNamespace(inserted=1, unchanged=0),
                state_dir=state, sleep=pauses.append)
    assert run_collection("KR", **args) == ("COMPLETE", 2, 2, 0, 0)
    assert pauses == [2.0]
    assert run_collection("KR", **args)[0] == "ALREADY_ATTEMPTED_OR_BUSY"
    assert len(calls) == 2


def test_failure_no_retry(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    calls = []
    def fetch(*args):
        calls.append(1)
        raise RuntimeError("synthetic private upstream detail")
    args = dict(clock=lambda: NOW, list_targets=lambda m: (Target(uuid4(), KR),),
                provider_factory=lambda: SimpleNamespace(fetch_daily=fetch),
                store=lambda *args: pytest.fail("must not store"),
                state_dir=state)
    assert run_collection("KR", **args) == ("STOPPED_ON_ERROR", 1, 0, 0, 0)
    assert run_collection("KR", **args)[0] == "ALREADY_ATTEMPTED_OR_BUSY"
    assert calls == [1]


def test_lock_and_limit(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    with reserve_run(state, "KR", NOW.date()) as first:
        assert first
        with reserve_run(state, "US", NOW.date()) as second:
            assert not second
    with pytest.raises(CollectionError, match="LIMIT"):
        run_collection("KR", clock=lambda: NOW,
                       list_targets=lambda m: tuple(Target(uuid4(), KR) for _ in range(MAX_TARGETS+1)),
                       provider_factory=lambda: pytest.fail("must not call"),
                       store=lambda *args: pytest.fail("must not store"), state_dir=state)


def test_default_off_before_db(monkeypatch):
    import app.md06_daily_collector as module
    monkeypatch.delenv("FOLIOSENTRY_MD06_AUTO_COLLECT_ENABLED", raising=False)
    monkeypatch.setattr(module, "get_engine", lambda: pytest.fail("must not open DB"))
    assert main(["--market", "KR", "--confirm-reference-collection"]) == 2


def test_gap_blocks_without_marker(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    gap_end = NOW.timestamp() + 3600
    readiness = TokenReadiness(TOKEN_ISSUE_GAP_ACTIVE, gap_ends_at=gap_end)
    result = run_collection(
        "KR", clock=lambda: NOW, list_targets=lambda m: (Target(uuid4(), KR),),
        provider_factory=lambda: pytest.fail("must not call provider"),
        store=lambda *args: pytest.fail("must not store"), state_dir=state,
        token_readiness=lambda: readiness, sleep=lambda *_: pytest.fail("no sleep"),
        max_defer_seconds=60,
    )
    assert result == ("TOKEN_NOT_READY_GAP", 0, 0, 0, 0)
    assert not any(state.glob("md06-*.attempted"))


def test_denied_not_deferred(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    result = run_collection(
        "KR", clock=lambda: NOW, list_targets=lambda m: (Target(uuid4(), KR),),
        provider_factory=lambda: pytest.fail("must not call provider"),
        store=lambda *args: pytest.fail("must not store"), state_dir=state,
        token_readiness=lambda: TokenReadiness(TOKEN_ISSUE_DENIED),
        sleep=lambda *_: pytest.fail("denied must not sleep"),
    )
    assert result == ("TOKEN_NOT_READY_DENIED", 0, 0, 0, 0)
    assert not any(state.glob("md06-*.attempted"))


def test_ops_race_defer_then_complete(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    clock = ControllableClock(OPS_RUN)
    gap_end = OPS_ISSUE.timestamp() + MIN_TOKEN_ISSUE_GAP
    assert gap_end - OPS_RUN.timestamp() == pytest.approx(0.093, abs=1e-6)
    inspections = {"n": 0}
    sleeps = []

    def inspect():
        inspections["n"] += 1
        if clock().timestamp() < gap_end:
            return TokenReadiness(TOKEN_ISSUE_GAP_ACTIVE, gap_ends_at=gap_end)
        return TokenReadiness(TOKEN_ISSUABLE)

    def sleep_hook(delay):
        sleeps.append(delay)
        clock.advance(delay)

    def fetch(identity, start, end, basis):
        assert end == date(2026, 12, 1) and basis == "RAW"
        return batch_at(date(2026, 12, 1), clock())

    result = run_collection(
        "KR", clock=clock, list_targets=lambda m: (Target(uuid4(), KR),),
        provider_factory=lambda: SimpleNamespace(fetch_daily=fetch),
        store=lambda t, b, n: SimpleNamespace(inserted=1, unchanged=0),
        state_dir=state, sleep=sleep_hook, token_readiness=inspect,
    )
    assert result == ("COMPLETE", 1, 1, 0, 0)
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(0.093, abs=1e-6)
    assert inspections["n"] >= 3  # preflight + post-defer + under-lock
    assert (state / "md06-KR-2026-12-02.attempted").is_file()


def test_gap_past_window_no_marker(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    # Local 11:59 with gap ending after noon → no defer, no marker.
    late = datetime(2026, 12, 2, 11, 59, tzinfo=ZoneInfo("Asia/Seoul"))
    gap_end = datetime(2026, 12, 2, 12, 30, tzinfo=ZoneInfo("Asia/Seoul")).timestamp()
    result = run_collection(
        "KR", clock=lambda: late, list_targets=lambda m: (Target(uuid4(), KR),),
        provider_factory=lambda: pytest.fail("must not call"),
        store=lambda *args: pytest.fail("must not store"), state_dir=state,
        token_readiness=lambda: TokenReadiness(TOKEN_ISSUE_GAP_ACTIVE, gap_ends_at=gap_end),
        sleep=lambda *_: pytest.fail("must not sleep past window"),
        max_defer_seconds=MAX_DEFER_SECONDS,
    )
    assert result == ("TOKEN_NOT_READY_GAP", 0, 0, 0, 0)
    assert not any(state.glob("md06-*.attempted"))


def test_defer_releases_collector_lock(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    clock = ControllableClock(OPS_RUN)
    gap_end = OPS_ISSUE.timestamp() + MIN_TOKEN_ISSUE_GAP
    sleeping = Event()
    resume = Event()
    other_got_lock = {"ok": False}

    def inspect():
        if clock().timestamp() < gap_end:
            return TokenReadiness(TOKEN_ISSUE_GAP_ACTIVE, gap_ends_at=gap_end)
        return TokenReadiness(TOKEN_USABLE)

    def sleep_hook(delay):
        sleeping.set()
        assert resume.wait(timeout=2)
        clock.advance(delay)

    def worker():
        run_collection(
            "KR", clock=clock, list_targets=lambda m: (Target(uuid4(), KR),),
            provider_factory=lambda: SimpleNamespace(
                fetch_daily=lambda *a: batch_at(date(2026, 12, 1), clock())),
            store=lambda t, b, n: SimpleNamespace(inserted=1, unchanged=0),
            state_dir=state, sleep=sleep_hook, token_readiness=inspect,
        )

    thread = Thread(target=worker)
    thread.start()
    assert sleeping.wait(timeout=2)
    with reserve_run(state, "US", date(2026, 12, 2)) as reserved:
        other_got_lock["ok"] = reserved is True
    resume.set()
    thread.join(timeout=2)
    assert other_got_lock["ok"]
    assert (state / "md06-KR-2026-12-02.attempted").is_file()
    assert (state / "md06-US-2026-12-02.attempted").is_file()


def test_before_marker_recheck_prevents_burn(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    states = [TokenReadiness(TOKEN_ISSUABLE), TokenReadiness(TOKEN_ISSUE_DENIED)]

    def inspect():
        return states.pop(0) if states else TokenReadiness(TOKEN_ISSUE_DENIED)

    result = run_collection(
        "KR", clock=lambda: NOW, list_targets=lambda m: (Target(uuid4(), KR),),
        provider_factory=lambda: pytest.fail("must not call"),
        store=lambda *args: pytest.fail("must not store"), state_dir=state,
        token_readiness=inspect, sleep=lambda *_: None,
    )
    assert result == ("TOKEN_NOT_READY_DENIED", 0, 0, 0, 0)
    assert not any(state.glob("md06-*.attempted"))


def test_post_marker_error_still_stops(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    result = run_collection(
        "KR", clock=lambda: NOW, list_targets=lambda m: (Target(uuid4(), KR),),
        provider_factory=lambda: SimpleNamespace(
            fetch_daily=lambda *a: (_ for _ in ()).throw(RuntimeError("x"))),
        store=lambda *args: pytest.fail("must not store"), state_dir=state,
        token_readiness=lambda: TokenReadiness(TOKEN_USABLE),
    )
    assert result == ("STOPPED_ON_ERROR", 1, 0, 0, 0)
    assert run_collection(
        "KR", clock=lambda: NOW, list_targets=lambda m: (Target(uuid4(), KR),),
        provider_factory=lambda: pytest.fail("must not retry"),
        store=lambda *args: pytest.fail("must not store"), state_dir=state,
        token_readiness=lambda: TokenReadiness(TOKEN_USABLE),
    )[0] == "ALREADY_ATTEMPTED_OR_BUSY"


def test_resolve_token_readiness_single_defer():
    clock = ControllableClock(OPS_RUN)
    window = collection_window("KR", OPS_RUN)
    gap_end = OPS_ISSUE.timestamp() + MIN_TOKEN_ISSUE_GAP
    sleeps = []

    def inspect():
        if clock().timestamp() < gap_end:
            return TokenReadiness(TOKEN_ISSUE_GAP_ACTIVE, gap_ends_at=gap_end)
        return TokenReadiness(TOKEN_ISSUABLE)

    assert resolve_token_readiness(
        inspect, market="KR", window=window, clock=clock,
        sleep=lambda d: (sleeps.append(d), clock.advance(d)),
    ) is None
    assert len(sleeps) == 1


def test_noon_boundary_before_marker_no_burn(tmp_path):
    """Exact local noon under collector lock aborts without marker."""
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    start = datetime(2026, 12, 2, 11, 59, 30, tzinfo=ZoneInfo("Asia/Seoul"))
    noon = datetime(2026, 12, 2, 12, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    clock = ControllableClock(start)
    assert collection_window("KR", noon) is None
    calls = {"n": 0}

    def inspect_then_noon():
        calls["n"] += 1
        # Unlocked readiness still inside window; advance to noon before lock.
        if calls["n"] == 1:
            clock.set(noon)
        return TokenReadiness(TOKEN_USABLE)

    result = run_collection(
        "KR", clock=clock, list_targets=lambda m: (Target(uuid4(), KR),),
        provider_factory=lambda: pytest.fail("must not call"),
        store=lambda *args: pytest.fail("must not store"), state_dir=state,
        token_readiness=inspect_then_noon, sleep=lambda *_: pytest.fail("no sleep"),
    )
    assert result == ("TOKEN_NOT_READY_DENIED", 0, 0, 0, 0)
    assert not any(state.glob("md06-*.attempted"))


def test_window_change_under_lock_without_token_gate(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    start = datetime(2026, 12, 2, 11, 50, tzinfo=ZoneInfo("Asia/Seoul"))
    clock = ControllableClock(start)
    # No token_readiness: window re-check still runs under lock before marker.
    # Mutate clock by replacing before_marker path via racing... use reserve_run
    # directly is covered elsewhere; here advance inside list_targets after window.
    seen = {"targets": False}

    def list_targets(market):
        seen["targets"] = True
        clock.set(datetime(2026, 12, 2, 12, 0, 0, tzinfo=ZoneInfo("Asia/Seoul")))
        return (Target(uuid4(), KR),)

    # Window at call start uses start time; after targets clock is noon.
    # run_collection captures window at beginning from start — but list_targets
    # advances clock before before_marker. before_marker must deny.
    clock.set(start)
    result = run_collection(
        "KR", clock=clock, list_targets=list_targets,
        provider_factory=lambda: pytest.fail("must not call"),
        store=lambda *args: pytest.fail("must not store"), state_dir=state,
    )
    assert seen["targets"] and result == ("TOKEN_NOT_READY_DENIED", 0, 0, 0, 0)
    assert not any(state.glob("md06-*.attempted"))


def test_cap_denied_does_not_create_marker(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    result = run_collection(
        "KR", clock=lambda: NOW, list_targets=lambda m: (Target(uuid4(), KR),),
        provider_factory=lambda: pytest.fail("must not call"),
        store=lambda *args: pytest.fail("must not store"), state_dir=state,
        token_readiness=lambda: TokenReadiness(TOKEN_ISSUE_DENIED),
    )
    assert result == ("TOKEN_NOT_READY_DENIED", 0, 0, 0, 0)
    assert not any(state.glob("md06-*.attempted"))


@pytest.mark.parametrize("where,exc,expected,attempts", [
    ("init", RuntimeError("synthetic private detail"), ("PROVIDER_INIT", "UNKNOWN"), 0),
    ("fetch", KisReadOnlyError("KIS_SHARED_TOKEN_REQUEST_FAILED"), ("FETCH", "TOKEN"), 1),
    ("fetch", KisReadOnlyError("KIS_SHARED_DAILY_CAP"), ("FETCH", "RATE_LIMIT"), 1),
    ("fetch", KisReadOnlyError("synthetic private token=secret"), ("FETCH", "KIS_ERROR"), 1),
    ("fetch", MarketDataContractError("synthetic private payload"), ("FETCH", "DATA_CONTRACT"), 1),
    ("batch", None, ("BATCH_CONTRACT", "COLLECTION_GUARD"), 1),
    ("quality", None, ("QUALITY", "QUALITY"), 1),
    ("store", PriceBarStorageError("PRICE_BAR_CONFLICT_NEEDS_REVIEW"), ("STORE", "PRICE_CONFLICT"), 1),
    ("store", SQLAlchemyError("synthetic private SQL"), ("STORE", "DB_ERROR"), 1),
    ("store", RuntimeError("synthetic private detail"), ("STORE", "UNKNOWN"), 1),
])
def test_safe_failure_stage_and_reason(tmp_path, where, exc, expected, attempts):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    failures, calls = [], []

    def fetch(*args):
        calls.append("fetch")
        if where == "fetch":
            raise exc
        if where == "batch":
            return object()
        if where == "quality":
            b = batch()
            return replace(b, bars=(replace(b.bars[0], low=Decimal("200")),))
        return batch()

    def factory():
        if where == "init":
            raise exc
        return SimpleNamespace(fetch_daily=fetch)

    def store(*args):
        calls.append("store")
        raise exc

    kwargs = dict(clock=lambda: NOW, list_targets=lambda m: (Target(uuid4(), KR),),
                  provider_factory=factory, store=store, state_dir=state,
                  on_failure=lambda *x: failures.append(x))
    assert run_collection("KR", **kwargs) == ("STOPPED_ON_ERROR", attempts, 0, 0, 0)
    assert failures == [expected]
    assert (state / "md06-KR-2026-11-24.attempted").is_file()
    before = list(calls)
    assert run_collection("KR", **kwargs)[0] == "ALREADY_ATTEMPTED_OR_BUSY"
    assert calls == before and failures == [expected]


def test_diagnostic_callback_failure_preserves_result(tmp_path):
    state = tmp_path / "private"
    state.mkdir(mode=0o700)

    def fail(*args):
        raise RuntimeError("synthetic private detail")

    result = run_collection("KR", clock=lambda: NOW,
                            list_targets=lambda m: (Target(uuid4(), KR),),
                            provider_factory=fail, store=fail, state_dir=state,
                            on_failure=fail)
    assert result == ("STOPPED_ON_ERROR", 0, 0, 0, 0)
    assert (state / "md06-KR-2026-11-24.attempted").is_file()
