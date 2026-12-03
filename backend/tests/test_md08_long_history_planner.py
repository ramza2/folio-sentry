"""Synthetic offline tests for MD08B1 planner + atomic progress store."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.md08_long_history_planner import (
    AUTO_REQUEST_CAP,
    MANUAL_REQUEST_CAP,
    MD08_SPEND_CAP,
    MD08C_CONTRACT,
    MAX_INCLUSIVE_CALENDAR_DAYS,
    BudgetLedgerInput,
    BudgetReservation,
    CalendarWindow,
    InstrumentPlan,
    Md06ScheduleInput,
    PilotApproval,
    PlannerError,
    allow_md08_for_market,
    assert_fetch_daily_window,
    classify_provider_reply_coverage,
    inclusive_calendar_days,
    kr_window_semantics_notes,
    md06_collection_window_open,
    md06_timer_fire_at,
    plan_contiguous_windows,
    plan_instrument,
    reserve_md08_budget,
    target_span_for_depth,
)
from app.md08_progress_store import (
    MAX_HTTP_WINDOW_REPLAYS,
    MAX_SAME_WINDOW_RESUME,
    PEER_STOP_REASON,
    STATE_FILE,
    STATE_LOCK_FILE,
    STORE_POLICY_VERSION,
    ConflictFailureRef,
    DbCommitProof,
    Md08ProgressStore,
    ProgressStoreError,
    instrument_key,
)

APPROVAL = PilotApproval(
    scope="PILOT_1Y_005930_AAPL",
    approval_id="owner-pilot-1y-001",
    approved_depth="1Y",
    approved_instruments=(("KR", "005930"), ("US", "AAPL")),
)


def _sched(market, *, targets=2, window=False, timer=False, lock=False, fire=None,
           clarity="KNOWN"):
    return Md06ScheduleInput(
        market=market,
        in_collection_window=window,
        timer_active=timer,
        collector_lock_held=lock,
        active_target_count=targets,
        schedule_clarity=clarity,
        next_timer_fire_at=fire,
    )


def _proof(store: Md08ProgressStore, key: str, window: CalendarWindow) -> DbCommitProof:
    job = store.load_job()
    return DbCommitProof(
        job_id=job.job_id,
        instrument_key=key,
        window_start=window.start,
        window_end=window.end,
        attempt_id=store.current_attempt_id(key),
    )


def _conflict_ref(store: Md08ProgressStore, key: str, window: CalendarWindow) -> ConflictFailureRef:
    job = store.load_job()
    return ConflictFailureRef(
        job_id=job.job_id,
        instrument_key=key,
        window_start=window.start,
        window_end=window.end,
        attempt_id=store.current_attempt_id(key),
    )


def test_inclusive_100_calendar_day_bound_and_reject_101():
    start = date(2024, 1, 1)
    end_100 = start + timedelta(days=99)
    assert inclusive_calendar_days(start, end_100) == MAX_INCLUSIVE_CALENDAR_DAYS
    assert assert_fetch_daily_window(start, end_100).inclusive_days == 100
    with pytest.raises(PlannerError, match="MD08_WINDOW_EXCEEDS_APP_CALENDAR_LIMIT"):
        assert_fetch_daily_window(start, end_100 + timedelta(days=1))


def test_leap_day_included_in_span_and_windows():
    end = date(2024, 12, 31)
    start, target_end = target_span_for_depth("1Y", end)
    assert (start, target_end) == (date(2024, 1, 2), end)
    windows = plan_contiguous_windows(start, end)
    covered = []
    for window in windows:
        day = window.start
        while day <= window.end:
            covered.append(day)
            day += timedelta(days=1)
    assert covered[0] == start and covered[-1] == end
    assert len(covered) == inclusive_calendar_days(start, end) == 365
    assert date(2024, 2, 29) in covered
    assert all(w.inclusive_days <= 100 for w in windows)


def test_windows_no_gap_dup_or_boundary_mismatch():
    start, end = date(2024, 1, 1), date(2024, 7, 15)
    windows = plan_contiguous_windows(start, end)
    assert windows[0].start == start and windows[-1].end == end
    assert len({(w.start, w.end) for w in windows}) == len(windows)
    expected = start
    for window in windows:
        assert window.start == expected
        expected = window.end + timedelta(days=1)
    assert expected == end + timedelta(days=1)


def test_kr_wording_calendar_days_are_not_trading_bar_claims():
    notes = kr_window_semantics_notes()
    assert "LE_100_CALENDAR_DAYS_DOES_NOT_MEAN_GT_100_VALID_TRADING_BARS" in notes
    plan = plan_instrument("KR", "005930", target_end=date(2026, 12, 1), depth="1Y",
                           approval=APPROVAL)
    assert plan.kr_calendar_days_are_not_trading_bar_counts is True
    assert plan.kr_official_max_rows_per_call == 100
    assert plan.coverage_verified is False


def test_pilot_approval_rejects_3y_and_extra_symbols():
    with pytest.raises(PlannerError, match="MD08_DEPTH_REQUIRES_SEPARATE_APPROVAL"):
        plan_instrument("KR", "005930", target_end=date(2026, 12, 1), depth="3Y",
                        approval=APPROVAL)
    with pytest.raises(PlannerError, match="MD08_INSTRUMENT_OUTSIDE_APPROVAL"):
        plan_instrument("KR", "000660", target_end=date(2026, 12, 1), depth="1Y",
                        approval=APPROVAL)


def test_us_dst_timer_fire_and_kr_window_heuristic():
    fire = md06_timer_fire_at("US", date(2026, 3, 8))
    assert fire.utcoffset() == timedelta(hours=-4)
    winter = md06_timer_fire_at("US", date(2026, 1, 7))
    assert winter.utcoffset() == timedelta(hours=-5)
    kr_open = datetime(2026, 12, 1, 7, 30, tzinfo=ZoneInfo("Asia/Seoul"))
    assert md06_collection_window_open("KR", kr_open) is True
    monday = datetime(2026, 11, 30, 7, 30, tzinfo=ZoneInfo("Asia/Seoul"))
    assert md06_collection_window_open("KR", monday) is False


def test_budget_reservation_both_markets_and_token_headroom():
    fire_kr = md06_timer_fire_at("KR", date(2026, 12, 2))
    fire_us = md06_timer_fire_at("US", date(2026, 12, 2))
    ledger = BudgetLedgerInput(
        used_requests_24h=5,
        request_cap=AUTO_REQUEST_CAP,
        md06_kr=_sched("KR", targets=3, fire=fire_kr),
        md06_us=_sched("US", targets=2, fire=fire_us),
        token_may_need_new_issue=True,
        token_usable_cached=False,
        token_new_issue_approved=True,
    )
    reserved = reserve_md08_budget(ledger)
    assert reserved.effective_cap == 40
    assert reserved.reserved_md06_slots == 5
    assert reserved.reserved_token_slots == 2
    assert reserved.spendable_for_md08 == 40 - 5 - 5 - 2
    assert reserved.pause_reason is None
    assert reserved.md08_spend_cap == 40


def test_md08_spend_cap_le_40_under_manual_ledger_60():
    ledger = BudgetLedgerInput(
        used_requests_24h=0,
        request_cap=MANUAL_REQUEST_CAP,
        md06_kr=_sched("KR", targets=0),
        md06_us=_sched("US", targets=0),
        token_may_need_new_issue=False,
        token_usable_cached=True,
        token_new_issue_approved=False,
    )
    reserved = reserve_md08_budget(ledger)
    assert reserved.request_cap == 60
    assert reserved.effective_cap == MD08_SPEND_CAP == 40
    # Usable token still reserves 1 quote slot under effective_cap 40.
    assert reserved.reserved_token_slots == 1
    assert reserved.spendable_for_md08 == 39
    assert reserved.spendable_for_md08 + reserved.used_requests_24h <= 40


def test_budget_used_at_40_pauses_even_under_shared_cap_60():
    ledger = BudgetLedgerInput(
        used_requests_24h=40,
        request_cap=MANUAL_REQUEST_CAP,
        md06_kr=_sched("KR", targets=0),
        md06_us=_sched("US", targets=0),
        token_may_need_new_issue=False,
        token_usable_cached=True,
        token_new_issue_approved=False,
    )
    reserved = reserve_md08_budget(ledger)
    assert reserved.effective_cap == 40
    assert reserved.spendable_for_md08 == 0
    assert reserved.pause_reason == "MD08_USED_AT_OR_ABOVE_SPEND_CAP"


def test_budget_token_unusable_without_new_issue_pauses():
    ledger = BudgetLedgerInput(
        used_requests_24h=0,
        request_cap=AUTO_REQUEST_CAP,
        md06_kr=_sched("KR", targets=0),
        md06_us=_sched("US", targets=0),
        token_may_need_new_issue=True,
        token_usable_cached=False,
        token_new_issue_approved=False,
    )
    reserved = reserve_md08_budget(ledger)
    assert reserved.spendable_for_md08 == 0
    assert reserved.pause_reason == "MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED"


def test_dual_market_schedule_unclear_fail_closed():
    with pytest.raises(PlannerError, match="MD08_MD06_SCHEDULE_UNCLEAR"):
        reserve_md08_budget(BudgetLedgerInput(
            used_requests_24h=0,
            request_cap=AUTO_REQUEST_CAP,
            md06_kr=_sched("KR", targets=1, clarity="UNCLEAR"),
            md06_us=_sched("US", targets=1),
            token_may_need_new_issue=False,
            token_usable_cached=True,
        ))


def test_budget_exhaust_pauses_and_caps_unchanged():
    ledger = BudgetLedgerInput(
        used_requests_24h=30,
        request_cap=AUTO_REQUEST_CAP,
        md06_kr=_sched("KR", targets=10, window=True),
        md06_us=_sched("US", targets=5, timer=True),
        token_may_need_new_issue=False,
        token_usable_cached=True,
        token_new_issue_approved=False,
    )
    reserved = reserve_md08_budget(ledger)
    assert reserved.effective_cap == 40
    assert reserved.spendable_for_md08 == 0
    assert reserved.pause_reason == "MD08_BUDGET_RESERVATION_SHORTFALL"


def test_allow_to_run_md06_first_and_budget():
    now = datetime(2026, 12, 1, 15, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    budget = BudgetReservation(
        request_cap=40, effective_cap=40, used_requests_24h=1, reserved_md06_slots=0,
        reserved_token_slots=1, reserved_total=1, spendable_for_md08=38, pause_reason=None,
    )
    kr = _sched("KR", targets=2)
    us = _sched("US", targets=2)
    ok = allow_md08_for_market(
        "KR", now, schedule=kr, md06_kr=kr, md06_us=us, budget=budget,
    )
    assert ok.allowed is True
    assert ok.planner_allow_is_not_execution_approval is True
    blocked = allow_md08_for_market(
        "KR", now, schedule=_sched("KR", targets=2, lock=True),
        md06_kr=_sched("KR", targets=2, lock=True), md06_us=us, budget=budget,
    )
    assert blocked.allowed is False
    assert blocked.reason_code == "MD08_MD06_LOCK_HELD"
    peer_busy = allow_md08_for_market(
        "KR", now, schedule=kr, md06_kr=kr,
        md06_us=_sched("US", targets=2, window=True), budget=budget,
    )
    assert peer_busy.allowed is False
    assert peer_busy.reason_code == "MD08_MD06_WINDOW_OPEN"


def test_empty_short_and_kr_100_never_prove_coverage():
    window = CalendarWindow(date(2026, 1, 1), date(2026, 1, 31))
    code, verified = classify_provider_reply_coverage(
        market="KR", window=window, returned_row_count=0,
    )
    assert code == "UNVERIFIED_COVERAGE_EMPTY" and verified is False
    code, verified = classify_provider_reply_coverage(
        market="KR", window=window, returned_row_count=100,
    )
    assert code == "UNVERIFIED_COVERAGE_KR_ROW_CAP_AMBIGUOUS" and verified is False


def test_md08c_contract_lock_check_alone_insufficient():
    assert MD08C_CONTRACT.real_md06_mutual_exclusion_required is True
    assert MD08C_CONTRACT.both_markets_md06_active_window_lock_service_priority is True
    assert MD08C_CONTRACT.bounded_slice_required is True
    assert MD08C_CONTRACT.planner_allow_is_not_execution_approval is True
    assert MD08C_CONTRACT.md08_spend_cap_le_40 is True
    assert MD08C_CONTRACT.lock_check_alone_insufficient is True


def _plans(end=date(2026, 12, 1)):
    return (
        plan_instrument("KR", "005930", target_end=end, depth="1Y", approval=APPROVAL),
        plan_instrument("US", "AAPL", target_end=end, depth="1Y", approval=APPROVAL),
    )


def test_progress_create_cancel_pause_resume(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    job = store.create_job(approval=APPROVAL, plans=_plans())
    assert job.state == "PENDING"
    assert (tmp_path / STATE_FILE).is_file()
    assert not list(tmp_path.glob("md08-progress-*.json"))

    store.start()
    paused = store.pause(reason="MD08_BUDGET_RESERVATION_SHORTFALL")
    assert paused.state == "PAUSED"
    resumed = store.resume()
    assert resumed.state == "RUNNING"
    cancelled = store.cancel()
    assert cancelled.state == "CANCELLED"
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_INVALID_TRANSITION"):
        store.resume()


def test_create_job_rejects_tampered_plan_span(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    good = _plans()
    tampered = replace(
        good[0],
        target_start=good[0].target_start - timedelta(days=30),
        windows=plan_contiguous_windows(
            good[0].target_start - timedelta(days=30), good[0].target_end,
        ),
    )
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_PLAN_APPROVAL_MISMATCH"):
        store.create_job(approval=APPROVAL, plans=(tampered, good[1]))


def test_advance_only_after_commit_and_crash_same_window(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    store.start()
    key = instrument_key("KR", "005930")
    window = store.current_window(key)
    assert window is not None
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_COMMIT_PROOF_MISMATCH"):
        store.advance_after_db_commit(
            key,
            DbCommitProof(
                store.load_job().job_id, key, window.start, window.end + timedelta(days=1),
                store.current_attempt_id(key),
            ),
            inserted=1,
        )
    before = store.load_progress(key)
    assert before.next_window_index == 0
    # Wait resume must not burn HTTP replay limit.
    store.pause(reason="MD08_BUDGET_RESERVATION_SHORTFALL")
    store.resume()
    waited = store.load_progress(key)
    assert waited.next_window_index == 0
    assert waited.same_window_resume_count == 0
    # Real HTTP interrupt replay burns toward max 3 (requires durable intent).
    store.record_http_intent(key)
    store.mark_http_request_attempted(key)
    store.pause(reason="MD08_HTTP_ATTEMPT_INTERRUPTED")
    store.resume_http_window_replay()
    mid = store.load_progress(key)
    assert mid.next_window_index == 0
    assert mid.same_window_resume_count == 1
    advanced = store.advance_after_db_commit(
        key, _proof(store, key, window), inserted=3, unchanged=1,
    )
    assert advanced.next_window_index == 1
    assert advanced.same_window_resume_count == 0
    assert advanced.coverage_verified is False


def test_wait_resume_does_not_burn_http_replay_limit(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    key = instrument_key("KR", "005930")
    store.start()
    for _ in range(MAX_HTTP_WINDOW_REPLAYS + 2):
        store.pause(reason="MD08_TOKEN_NOT_READY_GAP")
        store.resume()
    progress = store.load_progress(key)
    assert progress.same_window_resume_count == 0
    assert progress.state == "RUNNING"


def test_resume_limit_and_conflict_fail(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    key = instrument_key("US", "AAPL")
    peer = instrument_key("KR", "005930")
    store.start()
    for _ in range(MAX_SAME_WINDOW_RESUME):
        store.record_http_intent(key)
        store.mark_http_request_attempted(key)
        store.pause(reason="MD08_HTTP_ATTEMPT_INTERRUPTED")
        store.resume_http_window_replay()
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_RESUME_LIMIT"):
        store.record_http_intent(key)
        store.mark_http_request_attempted(key)
        store.pause(reason="MD08_HTTP_ATTEMPT_INTERRUPTED")
        store.resume_http_window_replay()

    store2 = Md08ProgressStore(tmp_path / "b")
    store2.create_job(approval=APPROVAL, plans=_plans())
    store2.start()
    window = store2.current_window(key)
    failed = store2.mark_conflict_failure(key, _conflict_ref(store2, key, window))
    assert failed.state == "FAILED"
    assert failed.conflict_count == 1
    assert store2.load_job().state == "FAILED"
    assert store2.load_progress(peer).state == "CANCELLED"
    assert store2.load_progress(peer).last_pause_reason == PEER_STOP_REASON
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_USE_CONFLICT_FAILURE"):
        store2_ok = Md08ProgressStore(tmp_path / "c")
        store2_ok.create_job(approval=APPROVAL, plans=_plans())
        store2_ok.start()
        w = store2_ok.current_window(key)
        store2_ok.advance_after_db_commit(key, _proof(store2_ok, key, w), conflict=1)


def test_processing_complete_still_coverage_unverified(tmp_path: Path):
    # Use a tiny synthetic target_end so 1Y still validates, then advance all windows
    # is too slow; instead shrink by creating job and advancing with truncated state
    # through recover-safe single-window rewrite is forbidden — use short target via
    # monkeypatch of DEPTH? Prefer looping first N windows only for one instrument
    # completeness via marking both instruments complete through successive advances
    # on a one-window plan built with a custom end that yields one window.
    end = date(2026, 1, 31)
    # Force 1-window by temporarily planning a short span through contiguous helper
    # is not allowed in create_job (must be exact 1Y). So advance every window for
    # both instruments would be ~4 each. Do it for correctness with a small helper.
    store = Md08ProgressStore(tmp_path)
    plans = _plans(end=end)
    store.create_job(approval=APPROVAL, plans=plans)
    store.start()
    for market, symbol in (("KR", "005930"), ("US", "AAPL")):
        key = instrument_key(market, symbol)
        while True:
            window = store.current_window(key)
            if window is None:
                break
            store.advance_after_db_commit(
                key, _proof(store, key, window), inserted=1, unverified_coverage=True,
            )
        done = store.load_progress(key)
        assert done.processing_complete is True
        assert done.coverage_verified is False
        assert done.history_end_proven is False
    job = store.load_job()
    assert job.state == "PROCESSING_COMPLETE"
    assert job.coverage_verified is False


def test_file_corruption_and_concurrency_guard(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    path = tmp_path / STATE_FILE
    path.write_text("{not-json", encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_CORRUPT"):
        store.load_job()

    clean = Md08ProgressStore(tmp_path / "clean")
    clean.create_job(approval=APPROVAL, plans=_plans())
    import fcntl
    import os
    lock_path = tmp_path / "clean" / STATE_LOCK_FILE
    fd = os.open(lock_path, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_LOCK_BUSY"):
            clean.load_job()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_unverified_coverage_stop_is_not_complete(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    store.start()
    key = instrument_key("KR", "005930")
    peer = instrument_key("US", "AAPL")
    stopped = store.mark_unverified_coverage_stop(key, reason="UNVERIFIED_COVERAGE_EMPTY")
    assert stopped.state == "COVERAGE_UNVERIFIED_STOP"
    assert stopped.processing_complete is False
    assert store.load_job().state == "COVERAGE_UNVERIFIED_STOP"
    assert store.load_progress(peer).state == "CANCELLED"


def test_terminal_job_stops_peers_preserves_complete(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    plans = _plans(end=date(2026, 1, 31))
    store.create_job(approval=APPROVAL, plans=plans)
    store.start()
    kr = instrument_key("KR", "005930")
    us = instrument_key("US", "AAPL")
    while True:
        window = store.current_window(kr)
        if window is None:
            break
        store.advance_after_db_commit(kr, _proof(store, kr, window), inserted=1)
    assert store.load_progress(kr).processing_complete is True
    assert store.load_progress(us).state == "RUNNING"
    store.fail_instrument(us, reason="MD08_TRANSPORT_HARD_ERROR")
    assert store.load_job().state == "FAILED"
    assert store.load_progress(us).state == "FAILED"
    assert store.load_progress(kr).state == "PROCESSING_COMPLETE"
    assert store.load_progress(kr).processing_complete is True


def test_transition_job_cannot_bypass_resume(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_RESUME_BYPASS_FORBIDDEN"):
        store.transition_job("RUNNING")
    store.start()
    store.pause(reason="MD08_PAUSED")
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_RESUME_BYPASS_FORBIDDEN"):
        store.transition_job("RUNNING")


def test_terminal_mutations_blocked(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    store.start()
    key = instrument_key("KR", "005930")
    store.fail_instrument(key, reason="MD08_TRANSPORT_HARD_ERROR")
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_TERMINAL_MUTATION_BLOCKED"):
        store.pause(reason="MD08_PAUSED")
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_TERMINAL_MUTATION_BLOCKED"):
        window = CalendarWindow(date(2026, 1, 1), date(2026, 1, 2))
        store.advance_after_db_commit(
            key,
            DbCommitProof(store.load_job().job_id, key, window.start, window.end, "0" * 8 + "-0000-0000-0000-" + "0" * 12),
            inserted=1,
        )


def test_commit_requires_running_and_bound_attempt(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    key = instrument_key("KR", "005930")
    window = store.current_window(key)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_COMMIT_REQUIRES_RUNNING"):
        store.advance_after_db_commit(key, _proof(store, key, window), inserted=1)
    store.start()
    attempt = store.current_attempt_id(key)
    bad = DbCommitProof(
        store.load_job().job_id, key, window.start, window.end,
        "11111111-1111-1111-1111-111111111111",
    )
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_COMMIT_PROOF_MISMATCH"):
        store.advance_after_db_commit(key, bad, inserted=1)
    assert store.current_attempt_id(key) == attempt


def test_negative_and_conflict_count_gates(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    store.start()
    key = instrument_key("KR", "005930")
    window = store.current_window(key)
    proof = _proof(store, key, window)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_COUNT_INVALID"):
        store.advance_after_db_commit(key, proof, inserted=-1)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_USE_CONFLICT_FAILURE"):
        store.advance_after_db_commit(key, proof, inserted=1, conflict=1)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_WINDOW_COUNT_EXCEEDS_DAYS"):
        store.advance_after_db_commit(
            key, proof, inserted=window.inclusive_days + 1, unchanged=0,
        )
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_CONFLICT_REF_REQUIRED"):
        store.mark_conflict_failure(key, proof)  # type: ignore[arg-type]


def test_load_revalidates_pilot_plan_contract(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    import json
    path = tmp_path / STATE_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    # Keep a valid contiguous cover of the same span, but non-canonical split:
    # move one day from window[1] into window[0] (window[1] is typically 100d).
    first_key = next(iter(data["instruments"]))
    windows = data["instruments"][first_key]["windows"]
    assert len(windows) >= 2
    first_end = date.fromisoformat(windows[0][1])
    second_start = date.fromisoformat(windows[1][0])
    assert second_start == first_end + timedelta(days=1)
    windows[0][1] = (first_end + timedelta(days=1)).isoformat()
    windows[1][0] = (first_end + timedelta(days=2)).isoformat()
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_PLAN_APPROVAL_MISMATCH"):
        store.load_job()

    store2 = Md08ProgressStore(tmp_path / "symbols")
    store2.create_job(approval=APPROVAL, plans=_plans())
    path2 = tmp_path / "symbols" / STATE_FILE
    data2 = json.loads(path2.read_text(encoding="utf-8"))
    data2["job"]["instrument_keys"] = ["KR:000660", "US:AAPL"]
    # Keep instruments keys mismatched → corrupt before approval revalidation.
    path2.write_text(json.dumps(data2), encoding="utf-8")
    path2.chmod(0o600)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_CORRUPT"):
        store2.load_job()

    store3 = Md08ProgressStore(tmp_path / "approval")
    store3.create_job(approval=APPROVAL, plans=_plans())
    path3 = tmp_path / "approval" / STATE_FILE
    data3 = json.loads(path3.read_text(encoding="utf-8"))
    data3["job"]["approval_id"] = "x"  # too short
    path3.write_text(json.dumps(data3), encoding="utf-8")
    path3.chmod(0o600)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_APPROVAL_SCOPE_FIXED"):
        store3.load_job()


def test_strict_json_rejects_type_coercion_and_approval_tamper(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    import json
    path = tmp_path / STATE_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    data["job"]["processing_complete"] = 0  # int, not bool
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_CORRUPT"):
        store.load_job()

    store2 = Md08ProgressStore(tmp_path / "tamper")
    store2.create_job(approval=APPROVAL, plans=_plans())
    path2 = tmp_path / "tamper" / STATE_FILE
    data2 = json.loads(path2.read_text(encoding="utf-8"))
    data2["job"]["target_depth"] = "3Y"
    path2.write_text(json.dumps(data2), encoding="utf-8")
    path2.chmod(0o600)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_APPROVAL_SCOPE_FIXED"):
        store2.load_job()


def test_fault_injection_init_transition_pre_post_commit(tmp_path: Path):
    """Crash points leave a single consistent state file (no multi-file split)."""
    store = Md08ProgressStore(tmp_path)
    # Init crash: no state file yet.
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_JOB_MISSING"):
        store.load_job()

    store.create_job(approval=APPROVAL, plans=_plans())
    assert (tmp_path / STATE_FILE).exists()
    store.start()
    key = instrument_key("KR", "005930")
    window = store.current_window(key)
    # Pre-commit crash: recover requires durable intent; burns replay, no cursor advance.
    before = store.load_progress(key)
    store.record_http_intent(key)
    store.recover_interrupted_running(reason="MD08_CRASH_RECOVERY")
    mid = store.load_progress(key)
    assert mid.next_window_index == before.next_window_index == 0
    assert mid.same_window_resume_count == before.same_window_resume_count + 1
    assert mid.current_attempt_id != before.current_attempt_id
    # Post-commit: advance once; second crash recovery on next window.
    store.advance_after_db_commit(key, _proof(store, key, window), inserted=2)
    after = store.load_progress(key)
    assert after.next_window_index == 1
    store.record_http_intent(key)
    store.recover_interrupted_running(reason="MD08_CRASH_RECOVERY")
    again = store.load_progress(key)
    assert again.next_window_index == 1
    assert again.same_window_resume_count == 1
