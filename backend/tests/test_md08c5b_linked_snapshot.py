"""MD08C5-B linked snapshot consumption and deterministic refresh races."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import shutil
from zoneinfo import ZoneInfo

import pytest

from app.md08_c4b_harness import prepare_scratch_workspace
from app.md08_c4b_oneshot import load_linked_ops_snapshot, snapshot_digest
from app.md08_md06_observation import (
    Md06ObservationError,
    Md06RealtimeScheduleProvider,
    synthetic_quiet_facts,
)
from app.md08_md06_ops_refresh import invalidate_ops_link

NOW = datetime(2026, 12, 1, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))


def _snapshot(mounts, now=NOW):
    return load_linked_ops_snapshot(
        projection_dir=mounts.host_md06_ro,
        kis_shared_dir=mounts.host_kis_shared,
        now=now,
    )


def _provider(mounts, *, digest=None, targets=None, now=lambda: NOW):
    return Md06RealtimeScheduleProvider(
        mounts.host_kis_shared,
        schedule_directory=mounts.host_md06_ro,
        require_split_roots=True,
        expected_snapshot_digest=digest,
        active_target_counts=targets or (lambda: (1, 1)),
        now=now,
    )


def _clarities(provider):
    return tuple(item.schedule_clarity for item in provider.observe())


def test_linked_provider_consumes_validated_observation_not_second_read(tmp_path):
    _, mounts, _ = prepare_scratch_workspace(tmp_path, now=NOW)
    provider = _provider(mounts, digest=snapshot_digest(_snapshot(mounts)))

    def forbidden():
        pytest.fail("linked provider must not re-read timer observation")

    provider._timer_facts = forbidden
    assert _clarities(provider) == ("KNOWN", "KNOWN")


def test_refresh_invalidating_link_during_provider_evaluation_blocks_both_markets(tmp_path):
    _, mounts, _ = prepare_scratch_workspace(tmp_path, now=NOW)
    digest = snapshot_digest(_snapshot(mounts))

    def targets():
        # Deterministic publisher interleave after the linked read and before
        # the result is returned, using the real publisher's invalidation API.
        invalidate_ops_link(mounts.host_kis_shared)
        return 1, 1

    assert _clarities(_provider(mounts, digest=digest, targets=targets)) == (
        "UNCLEAR", "UNCLEAR",
    )


def test_bound_worker_rejects_new_valid_generation_but_unbound_can_read_it(tmp_path):
    _, mounts, _ = prepare_scratch_workspace(tmp_path, now=NOW)
    digest = snapshot_digest(_snapshot(mounts))
    later = NOW + timedelta(seconds=1)
    _, newer, _ = prepare_scratch_workspace(tmp_path, now=later)
    assert snapshot_digest(_snapshot(newer, later)) != digest

    # Reproduce a complete coherent replacement in scratch, without touching
    # any operational paths. Invalidate link first, publish link last.
    invalidate_ops_link(mounts.host_kis_shared)
    for source in newer.host_md06_ro.iterdir():
        if source.is_file():
            shutil.copyfile(source, mounts.host_md06_ro / source.name)
    for name in ("md06-host-observation.json", "md06-ops-link.json"):
        destination = mounts.host_kis_shared / name
        shutil.copyfile(newer.host_kis_shared / name, destination)
        destination.chmod(0o600)

    assert snapshot_digest(_snapshot(mounts, later)) == snapshot_digest(
        _snapshot(newer, later),
    )
    assert _clarities(_provider(mounts, digest=digest, now=lambda: later)) == (
        "UNCLEAR", "UNCLEAR",
    )
    assert _clarities(_provider(mounts, now=lambda: later)) == ("KNOWN", "KNOWN")


def test_bound_worker_rejects_expired_observation(tmp_path):
    _, mounts, _ = prepare_scratch_workspace(tmp_path, now=NOW)
    digest = snapshot_digest(_snapshot(mounts))
    assert _clarities(_provider(
        mounts, digest=digest, now=lambda: NOW + timedelta(seconds=61),
    )) == ("UNCLEAR", "UNCLEAR")


def test_bound_worker_rejects_injected_timer_provider(tmp_path):
    _, mounts, _ = prepare_scratch_workspace(tmp_path, now=NOW)
    with pytest.raises(Md06ObservationError, match="MD08_C5B_BOUND_PROVIDER_INVALID"):
        Md06RealtimeScheduleProvider(
            mounts.host_kis_shared,
            schedule_directory=mounts.host_md06_ro,
            expected_snapshot_digest=snapshot_digest(_snapshot(mounts)),
            timer_facts=lambda: synthetic_quiet_facts(NOW),
        )


def test_bound_worker_rejects_digest_mismatch(tmp_path):
    _, mounts, _ = prepare_scratch_workspace(tmp_path, now=NOW)
    assert _clarities(_provider(mounts, digest="0" * 64)) == ("UNCLEAR", "UNCLEAR")
