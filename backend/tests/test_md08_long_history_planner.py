"""Synthetic offline tests for MD08B1 planner + progress store."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.md08_long_history_planner import (
    AUTO_REQUEST_CAP,
    MANUAL_REQUEST_CAP,
    MD08C_CONTRACT,
    MAX_INCLUSIVE_CALENDAR_DAYS,
    BudgetLedgerInput,
    BudgetReservation,
    CalendarWindow,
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
    MAX_SAME_WINDOW_RESUME,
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


def _sched(market, *, targets=2, window=False, timer=False, lock=False, fire=None):
    return Md06ScheduleInput(
        market=market,
        in_collection_window=window,
        timer_active=timer,
        collector_lock_held=lock,
        active_target_count=targets,
        next_timer_fire_at=fire,
    )


def test_inclusive_100_calendar_day_bound_and_reject_101():
    start = date(2024, 1, 1)
    end_100 = start + timedelta(days=99)
    assert inclusive_calendar_days(start, end_100) == MAX_INCLUSIVE_CALENDAR_DAYS
    assert assert_fetch_daily_window(start, end_100).inclusive_days == 100
    with pytest.raises(PlannerError, match="MD08_WINDOW_EXCEEDS_APP_CALENDAR_LIMIT"):
        assert_fetch_daily_window(start, end_100 + timedelta(days=1))


def test_leap_day_included_in_span_and_windows():
    # 365 inclusive days ending 2024-12-31 starts 2024-01-02 and includes 2024-02-29.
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
    assert "KR_OFFICIAL_EXAMPLE_LE_100_ROWS_PER_CALL" in notes
    assert "US_MAX_ROWS_DEPTH_CONTINUATION_UNCONFIRMED" in notes
    plan = plan_instrument("KR", "005930", target_end=date(2026, 12, 1), depth="1Y",
                           approval=APPROVAL)
    assert plan.kr_calendar_days_are_not_trading_bar_counts is True
    assert plan.kr_official_max_rows_per_call == 100
    assert plan.us_max_rows_per_call is None
    assert plan.coverage_verified is False
    assert plan.history_end_proven is False


def test_pilot_approval_rejects_3y_and_extra_symbols():
    with pytest.raises(PlannerError, match="MD08_DEPTH_REQUIRES_SEPARATE_APPROVAL"):
        plan_instrument("KR", "005930", target_end=date(2026, 12, 1), depth="3Y",
                        approval=APPROVAL)
    with pytest.raises(PlannerError, match="MD08_INSTRUMENT_OUTSIDE_APPROVAL"):
        plan_instrument("KR", "000660", target_end=date(2026, 12, 1), depth="1Y",
                        approval=APPROVAL)
    bad = PilotApproval(
        scope="PILOT_1Y_005930_AAPL",
        approval_id="owner-pilot-1y-001",
        approved_depth="1Y",
        approved_instruments=(("KR", "005930"), ("US", "AAPL")),
        allow_auto_depth_expansion=True,  # type: ignore[arg-type]
    )
    with pytest.raises(PlannerError, match="MD08_AUTO_DEPTH_EXPANSION_FORBIDDEN"):
        plan_instrument("US", "AAPL", target_end=date(2026, 12, 1), depth="1Y", approval=bad)


def test_us_dst_timer_fire_and_kr_window_heuristic():
    # US spring forward 2026-03-08; timer fire stays 07:00 America/New_York.
    fire = md06_timer_fire_at("US", date(2026, 3, 8))
    assert fire.tzinfo == ZoneInfo("America/New_York")
    assert fire.hour == 7
    assert fire.utcoffset() == timedelta(hours=-4)  # EDT
    winter = md06_timer_fire_at("US", date(2026, 1, 7))
    assert winter.utcoffset() == timedelta(hours=-5)  # EST

    # KR Tue 07:30 KST is inside MD06 window; US same UTC instant may differ.
    kr_open = datetime(2026, 12, 1, 7, 30, tzinfo=ZoneInfo("Asia/Seoul"))
    assert md06_collection_window_open("KR", kr_open) is True
    # Monday is outside weekday heuristic.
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
    )
    reserved = reserve_md08_budget(ledger)
    assert reserved.reserved_md06_slots == 5
    assert reserved.reserved_token_slots == 2
    assert reserved.spendable_for_md08 == 40 - 5 - 5 - 2
    assert reserved.pause_reason is None
    assert reserved.auto_cap == 40 and reserved.manual_cap == 60


def test_budget_exhaust_pauses_and_caps_unchanged():
    ledger = BudgetLedgerInput(
        used_requests_24h=30,
        request_cap=AUTO_REQUEST_CAP,
        md06_kr=_sched("KR", targets=10, window=True),
        md06_us=_sched("US", targets=5, timer=True),
        token_may_need_new_issue=False,
        token_usable_cached=True,
    )
    reserved = reserve_md08_budget(ledger)
    assert reserved.spendable_for_md08 == 0
    assert reserved.pause_reason == "MD08_BUDGET_RESERVATION_SHORTFALL"
    with pytest.raises(PlannerError, match="MD08_REQUEST_CAP_INVALID"):
        reserve_md08_budget(BudgetLedgerInput(
            used_requests_24h=0, request_cap=99,
            md06_kr=_sched("KR", targets=0), md06_us=_sched("US", targets=0),
            token_may_need_new_issue=False, token_usable_cached=True,
        ))
    with pytest.raises(PlannerError, match="MD08_MD06_TARGET_COUNT_EXCEEDS_MAX"):
        reserve_md08_budget(BudgetLedgerInput(
            used_requests_24h=0, request_cap=MANUAL_REQUEST_CAP,
            md06_kr=_sched("KR", targets=16), md06_us=_sched("US", targets=0),
            token_may_need_new_issue=False, token_usable_cached=True,
        ))


def test_allow_to_run_md06_first_and_budget():
    now = datetime(2026, 12, 1, 15, 0, tzinfo=ZoneInfo("Asia/Seoul"))  # outside KR window
    budget = BudgetReservation(
        request_cap=40, used_requests_24h=1, reserved_md06_slots=0,
        reserved_token_slots=1, reserved_total=1, spendable_for_md08=38, pause_reason=None,
    )
    ok = allow_md08_for_market(
        "KR", now, schedule=_sched("KR", targets=2), budget=budget,
    )
    assert ok.allowed is True
    blocked = allow_md08_for_market(
        "KR", now, schedule=_sched("KR", targets=2, lock=True), budget=budget,
    )
    assert blocked.allowed is False and blocked.reason_code == "MD08_MD06_LOCK_HELD"
    open_win = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    win = allow_md08_for_market(
        "KR", open_win, schedule=_sched("KR", targets=2, window=True), budget=budget,
    )
    assert win.reason_code == "MD08_MD06_WINDOW_OPEN"
    empty = BudgetReservation(
        request_cap=40, used_requests_24h=40, reserved_md06_slots=0,
        reserved_token_slots=0, reserved_total=0, spendable_for_md08=0,
        pause_reason="MD08_BUDGET_RESERVATION_SHORTFALL",
    )
    assert allow_md08_for_market(
        "US", now, schedule=_sched("US", targets=1), budget=empty,
    ).reason_code == "MD08_BUDGET_RESERVATION_SHORTFALL"


def test_empty_short_and_kr_100_never_prove_coverage():
    window = CalendarWindow(date(2026, 1, 1), date(2026, 1, 31))
    code, verified = classify_provider_reply_coverage(
        market="KR", window=window, returned_row_count=0,
    )
    assert code == "UNVERIFIED_COVERAGE_EMPTY" and verified is False
    code, verified = classify_provider_reply_coverage(
        market="US", window=window, returned_row_count=1,
    )
    assert code == "UNVERIFIED_COVERAGE_SHORT" and verified is False
    code, verified = classify_provider_reply_coverage(
        market="KR", window=window, returned_row_count=100,
    )
    assert code == "UNVERIFIED_COVERAGE_KR_ROW_CAP_AMBIGUOUS" and verified is False


def test_md08c_contract_lock_check_alone_insufficient():
    assert MD08C_CONTRACT.real_md06_mutual_exclusion_required is True
    assert MD08C_CONTRACT.bounded_slice_required is True
    assert MD08C_CONTRACT.pre_http_revalidation_required is True
    assert MD08C_CONTRACT.lock_check_alone_insufficient is True
    assert MD08C_CONTRACT.planner_output_is_not_live_safety_proof is True
    assert MD08C_CONTRACT.progress_advance_only_after_db_commit is True
    assert MD08C_CONTRACT.empty_short_never_proves_coverage_or_history_end is True


def _plans(end=date(2026, 12, 1)):
    return (
        plan_instrument("KR", "005930", target_end=end, depth="1Y", approval=APPROVAL),
        plan_instrument("US", "AAPL", target_end=end, depth="1Y", approval=APPROVAL),
    )


def test_progress_create_cancel_fail_pause_resume(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    job = store.create_job(approval=APPROVAL, plans=_plans())
    assert job.state == "PENDING"
    assert job.coverage_verified is False and job.processing_complete is False
    kr = instrument_key("KR", "005930")
    assert store.current_window(kr) == _plans()[0].windows[0]

    store.transition_job("RUNNING")
    paused = store.pause(reason="MD08_BUDGET_RESERVATION_SHORTFALL")
    assert paused.state == "PAUSED"
    resumed = store.resume()
    assert resumed.state == "RUNNING"
    cancelled = store.cancel()
    assert cancelled.state == "CANCELLED"
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_INVALID_TRANSITION"):
        store.resume()


def test_advance_only_after_commit_and_crash_same_window(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    plans = _plans()
    store.create_job(approval=APPROVAL, plans=plans)
    store.transition_job("RUNNING")
    key = instrument_key("KR", "005930")
    window = store.current_window(key)
    assert window is not None
    # Without commit proof / wrong window → no advance.
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_COMMIT_PROOF_MISMATCH"):
        store.advance_after_db_commit(
            key,
            DbCommitProof(key, window.start, window.end + timedelta(days=1)),
            inserted=1,
        )
    before = store.load_progress(key)
    assert before.next_window_index == 0 and before.windows_done == 0
    # Simulate crash: resume increments same-window counter, cursor unchanged.
    store.pause(reason="MD08_CRASH_SIM")
    store.resume()
    mid = store.load_progress(key)
    assert mid.next_window_index == 0
    assert mid.same_window_resume_count == 1
    # After explicit commit proof, cursor advances and resume count resets.
    advanced = store.advance_after_db_commit(
        key, DbCommitProof(key, window.start, window.end), inserted=3, unchanged=1,
    )
    assert advanced.next_window_index == 1
    assert advanced.windows_done == 1
    assert advanced.same_window_resume_count == 0
    assert advanced.coverage_verified is False


def test_resume_limit_and_conflict_fail(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    key = instrument_key("US", "AAPL")
    store.transition_job("RUNNING")
    for _ in range(MAX_SAME_WINDOW_RESUME):
        store.pause(reason="MD08_TOKEN_NOT_READY_GAP")
        store.resume()
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_RESUME_LIMIT"):
        store.pause(reason="MD08_TOKEN_NOT_READY_GAP")
        store.resume()
    # Fresh store path for conflict
    store2 = Md08ProgressStore(tmp_path / "b")
    store2.create_job(approval=APPROVAL, plans=_plans())
    store2.transition_job("RUNNING")
    window = store2.current_window(key)
    failed = store2.advance_after_db_commit(
        key, DbCommitProof(key, window.start, window.end), conflict=1,
    )
    assert failed.state == "FAILED"
    assert store2.load_job().state == "FAILED"


def test_processing_complete_still_coverage_unverified(tmp_path: Path):
    # Tiny synthetic plans via monkeypatched short windows: create job then
    # manually rewrite progress windows to a single window for speed.
    store = Md08ProgressStore(tmp_path)
    plans = _plans()
    store.create_job(approval=APPROVAL, plans=plans)
    store.transition_job("RUNNING")
    for market, symbol in (("KR", "005930"), ("US", "AAPL")):
        key = instrument_key(market, symbol)
        progress = store.load_progress(key)
        # Replace with one-window plan through public advance path by carving
        # a temporary store file — keep using advance_after_db_commit only.
        single = CalendarWindow(date(2026, 11, 1), date(2026, 11, 30))
        payload = {
            "job_id": progress.job_id,
            "instrument_key": key,
            "market": market,
            "symbol": symbol,
            "target_start": single.start.isoformat(),
            "target_end": single.end.isoformat(),
            "windows": [[single.start.isoformat(), single.end.isoformat()]],
            "next_window_index": 0,
            "windows_done": 0,
            "state": "RUNNING",
            "same_window_resume_count": 0,
            "inserted_count": 0,
            "unchanged_count": 0,
            "conflict_count": 0,
            "unverified_coverage": False,
            "last_pause_reason": None,
            "coverage_verified": False,
            "history_end_proven": False,
            "processing_complete": False,
            "updated_at": progress.updated_at,
            "policy_version": progress.policy_version,
        }
        from app import md08_progress_store as mod
        mod._atomic_write(tmp_path, f"md08-progress-{market}_{symbol}.json", payload)
        done = store.advance_after_db_commit(
            key, DbCommitProof(key, single.start, single.end), inserted=10,
            unverified_coverage=True,
        )
        assert done.processing_complete is True
        assert done.coverage_verified is False
        assert done.history_end_proven is False
        assert done.unverified_coverage is True
        assert done.state == "PROCESSING_COMPLETE"
    job = store.load_job()
    assert job.state == "PROCESSING_COMPLETE"
    assert job.processing_complete is True
    assert job.coverage_verified is False
    assert job.history_end_proven is False


def test_file_corruption_and_concurrency_guard(tmp_path: Path):
    store = Md08ProgressStore(tmp_path)
    store.create_job(approval=APPROVAL, plans=_plans())
    job_path = tmp_path / "md08-job.json"
    job_path.write_text("{not-json", encoding="utf-8")
    job_path.chmod(0o600)
    with pytest.raises(ProgressStoreError, match="MD08_PROGRESS_CORRUPT"):
        store.load_job()

    clean = Md08ProgressStore(tmp_path / "clean")
    clean.create_job(approval=APPROVAL, plans=_plans())
    import fcntl
    import os
    lock_path = tmp_path / "clean" / "md08-job.lock"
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
    store.transition_job("RUNNING")
    key = instrument_key("KR", "005930")
    stopped = store.mark_unverified_coverage_stop(
        key, reason="UNVERIFIED_COVERAGE_EMPTY",
    )
    assert stopped.state == "COVERAGE_UNVERIFIED_STOP"
    assert stopped.processing_complete is False
    assert stopped.coverage_verified is False
    assert stopped.history_end_proven is False
    assert store.load_job().state == "COVERAGE_UNVERIFIED_STOP"
