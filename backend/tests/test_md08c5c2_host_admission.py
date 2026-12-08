"""MD08C5-C2 deterministic host admission; no real systemctl or Docker."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.md08_c4b_harness import (
    _fake_show,
    _usec,
    _valid_next_fires,
    prepare_scratch_workspace,
)
from app.md08_c4b_oneshot import OneshotError, estimate_run_budget_seconds
from app.md08_c5c2_host_admission import (
    bounded_worker_timeout,
    validate_host_admission,
    validate_run_budget,
)
from app.md08_md06_ops_refresh import (
    invalidate_ops_link,
    refresh_projection_and_observation,
)

NOW = datetime(2026, 12, 1, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))


def _host(tmp_path, now=NOW):
    root, mounts, _ = prepare_scratch_workspace(tmp_path, now=now)
    kr, us = _valid_next_fires(now)
    table = _fake_show(now=now, kr_next=kr, us_next=us)
    timer = table["foliosentry-backup.timer"]
    timer.update(ActiveState="active", SubState="waiting", UnitFileState="enabled",
                 NextElapseUSecRealtime=_usec(now + timedelta(hours=3)))
    refresh_projection_and_observation(
        source_config_dir=root / "config",
        projection_dir=mounts.host_md06_ro,
        kis_shared_dir=mounts.host_kis_shared,
        lock_root=mounts.host_kis_shared,
        show=lambda unit: table[unit],
        now=now,
    )
    return mounts, table


def _admit(mounts, show, *, wall=lambda: NOW, mono=lambda: 100.0):
    return validate_host_admission(
        mounts=mounts, run_budget_seconds=80.0, show=show,
        wall_clock=wall, mono_clock=mono,
    )


def test_real_host_admission_contract_matches_all_six_unit_reads(tmp_path):
    mounts, table = _host(tmp_path)
    seen = []

    def show(unit):
        seen.append(unit)
        return table[unit]

    admission = _admit(mounts, show)
    assert set(seen) == set(table) and len(seen) == 6
    assert admission.deadline_monotonic == 180.0
    assert admission.elapsed_seconds == 0.0
    assert bounded_worker_timeout(requested=30, deadline_monotonic=180,
                                  now_monotonic=130) == 20


@pytest.mark.parametrize("unit", [
    "foliosentry-collect@KR.service",
    "foliosentry-collect@US.service",
    "foliosentry-backup.service",
])
def test_fresh_host_service_change_blocks_old_quiet_snapshot(tmp_path, unit):
    mounts, table = _host(tmp_path)
    table[unit].update(ActiveState="active", SubState="running")
    with pytest.raises(OneshotError, match="MD08_C5C2_HOST_SNAPSHOT_MISMATCH"):
        _admit(mounts, lambda u: table[u])


def test_changed_host_backup_timer_blocks_old_snapshot(tmp_path):
    mounts, table = _host(tmp_path)
    table["foliosentry-backup.timer"]["NextElapseUSecRealtime"] = _usec(
        NOW + timedelta(minutes=4),
    )
    with pytest.raises(OneshotError, match="MD08_C5C2_HOST_SNAPSHOT_MISMATCH"):
        _admit(mounts, lambda u: table[u])


def test_host_systemctl_failure_is_not_quiet(tmp_path):
    mounts, table = _host(tmp_path)

    def show(unit):
        if unit == "foliosentry-backup.service":
            raise OSError("synthetic")
        return table[unit]

    with pytest.raises(OneshotError, match="MD08_C5C2_HOST_SNAPSHOT_MISMATCH"):
        _admit(mounts, show)


def test_link_invalidation_during_host_read_blocks_admission(tmp_path):
    mounts, table = _host(tmp_path)

    def show(unit):
        if unit == "foliosentry-backup.service":
            invalidate_ops_link(mounts.host_kis_shared)
        return table[unit]

    with pytest.raises(OneshotError, match="OPS_LINK_MISSING"):
        _admit(mounts, show)


def test_host_read_deadline_and_clock_jump_fail_closed(tmp_path):
    mounts, table = _host(tmp_path)
    for wall_seconds, mono_seconds in ((13, 13), (10, 1)):
        walls = iter((NOW, NOW + timedelta(seconds=wall_seconds)))
        monos = iter((100.0, 100.0 + mono_seconds))
        with pytest.raises(OneshotError, match="MD08_C5C2_HOST_ADMISSION_DEADLINE"):
            _admit(mounts, lambda u: table[u], wall=lambda: next(walls),
                   mono=lambda: next(monos))


def test_insufficient_observation_start_headroom_blocks(tmp_path):
    mounts, table = _host(tmp_path)
    with pytest.raises(OneshotError, match="MD08_C5C2_OBSERVATION_START_HEADROOM"):
        _admit(mounts, lambda u: table[u], wall=lambda: NOW + timedelta(seconds=51))


def test_market_window_approaching_before_timer_blocks(tmp_path):
    now = NOW.replace(hour=5, minute=59)
    mounts, table = _host(tmp_path, now)
    with pytest.raises(OneshotError, match="MD08_C5C2_HOST_PRIORITY_BLOCKED"):
        _admit(mounts, lambda u: table[u], wall=lambda: now)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, 0.0])
def test_invalid_budget_not_admitted(bad):
    with pytest.raises(OneshotError, match="MD08_C5C2_RUN_BUDGET_INVALID"):
        validate_run_budget(bad)
    with pytest.raises(OneshotError, match="MD08_C4B_HARD_TIMEOUT_INVALID"):
        estimate_run_budget_seconds(bad)


def test_startup_exhausts_worker_budget():
    with pytest.raises(OneshotError, match="MD08_C5C2_WORKER_BUDGET_EXHAUSTED"):
        bounded_worker_timeout(requested=30, deadline_monotonic=180,
                               now_monotonic=150)


@pytest.mark.parametrize("outer,expected", [(150.0, 150.0), (200.0, 180.0)])
def test_host_admission_never_extends_outer_deadline(tmp_path, outer, expected):
    mounts, table = _host(tmp_path)
    admission = validate_host_admission(
        mounts=mounts, run_budget_seconds=80.0, show=lambda u: table[u],
        wall_clock=lambda: NOW, mono_clock=lambda: 100.0,
        outer_deadline_monotonic=outer,
    )
    assert admission.deadline_monotonic == expected


@pytest.mark.parametrize("outer", [130.0, float("nan"), True])
def test_invalid_or_exhausted_outer_deadline_blocks_before_reads(tmp_path, outer):
    mounts, _ = _host(tmp_path)
    with pytest.raises(OneshotError, match="MD08_C5C2_(WORKER_BUDGET_EXHAUSTED|HOST_DEADLINE_INVALID)"):
        validate_host_admission(
            mounts=mounts, run_budget_seconds=80.0, show=lambda u: pytest.fail("systemctl read"),
            wall_clock=lambda: NOW, mono_clock=lambda: 100.0,
            outer_deadline_monotonic=outer,
        )
