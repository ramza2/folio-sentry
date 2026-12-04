"""Offline backup priority at admission and during linked evaluation."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from zoneinfo import ZoneInfo

import pytest

from app.md08_c4b_harness import prepare_scratch_workspace
from app.md08_c4b_oneshot import (
    OneshotError,
    load_and_bind_linked_snapshot_for_worker,
    load_linked_ops_snapshot,
    snapshot_digest,
)
from app.md08_md06_observation import Md06RealtimeScheduleProvider
from app.md08_md06_observation_writer import (
    ObservationWriterError,
    assert_backup_observation_allows,
)

NOW = datetime(2026, 12, 1, 0, 0, tzinfo=ZoneInfo("Asia/Seoul"))


def _fixture(tmp_path):
    _, mounts, _ = prepare_scratch_workspace(tmp_path, now=NOW)
    obs = mounts.host_kis_shared / "md06-host-observation.json"
    return mounts, obs, json.loads(obs.read_bytes())


def _raw(data):
    return json.dumps(data).encode("utf-8")


def test_backup_writer_emits_explicit_facts(tmp_path):
    _, obs, data = _fixture(tmp_path)
    assert data["backup"]["clarity"] == "KNOWN"
    assert_backup_observation_allows(obs.read_bytes(), now=NOW)


@pytest.mark.parametrize("change", ["missing", "unknown", "running", "malformed",
                                     "expired", "overdue", "enabled_no_next"])
def test_backup_invalid_or_unsafe_facts_block_admission(tmp_path, change):
    mounts, obs, data = _fixture(tmp_path)
    block = data["backup"]
    if change == "missing":
        del data["backup"]
    elif change == "unknown":
        block["clarity"] = "UNCLEAR"
    elif change == "running":
        block["service_active"] = True
    elif change == "malformed":
        block["imminent"] = "false"
    elif change == "expired":
        block["observed_at"] = (NOW - timedelta(seconds=61)).isoformat()
    elif change == "overdue":
        block["next_fire_at"] = NOW.isoformat()
    elif change == "enabled_no_next":
        block["unit_file_state"] = "enabled"
        block["next_fire_at"] = None
    obs.write_bytes(_raw(data))
    with pytest.raises(OneshotError, match="MD08_C5C_BACKUP_OBSERVATION_BLOCKED"):
        load_and_bind_linked_snapshot_for_worker(
            projection_dir=mounts.host_md06_ro,
            kis_shared_dir=mounts.host_kis_shared,
            now=NOW, run_budget_seconds=60,
        )


def test_backup_horizon_recomputed_during_provider_evaluation(tmp_path):
    mounts, obs, data = _fixture(tmp_path)
    data["backup"]["next_fire_at"] = (NOW + timedelta(seconds=301)).isoformat()
    data["backup"]["imminent"] = False
    obs.write_bytes(_raw(data))
    current = NOW
    assert_backup_observation_allows(obs.read_bytes(), now=current)
    snap = load_linked_ops_snapshot(
        projection_dir=mounts.host_md06_ro,
        kis_shared_dir=mounts.host_kis_shared,
        now=current,
    )

    def targets():
        nonlocal current
        current += timedelta(seconds=2)
        return 1, 1

    provider = Md06RealtimeScheduleProvider(
        mounts.host_kis_shared,
        schedule_directory=mounts.host_md06_ro,
        require_split_roots=True,
        expected_snapshot_digest=snapshot_digest(snap),
        active_target_counts=targets,
        now=lambda: current,
    )
    assert tuple(s.schedule_clarity for s in provider()) == ("UNCLEAR", "UNCLEAR")
    with pytest.raises(ObservationWriterError, match="MD08_C5C_BACKUP_OBSERVATION_BLOCKED"):
        assert_backup_observation_allows(obs.read_bytes(), now=current)
