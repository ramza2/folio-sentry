"""MD08C4-B: dedicated oneshot collector contracts (offline / default OFF)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.md08_c4b_harness import (
    HARNESS_CASES,
    assert_harness_invariants,
    cloud_na_case_ids,
    cloud_pass_case_ids,
    mini_pc_procedure_lines,
)
from app.md08_c4b_oneshot import (
    COLLECTOR_CONTAINER_NAME,
    LABEL_PROJECT,
    LABEL_RUN_ID,
    MD08C4B_DOCKER_EXEC_COLLECT_WINDOW_STILL_BLOCKED,
    MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED,
    MountPlan,
    OneshotError,
    acquire_run_lock,
    assert_backup_allows_launch,
    assert_md06_headroom_allows,
    assert_ops_env_rejects_synthetic_mix,
    assert_ops_launcher_allowed,
    build_oneshot_launch_plan,
    docker_ps_label_filter_argv,
    docker_run_argv,
    docker_stop_rm_argv,
    earliest_md06_pressure_at,
    estimate_run_budget_seconds,
    load_linked_ops_snapshot,
    new_run_id,
    release_run_lock,
    revalidate_pre_launch,
    snapshot_digest,
    validate_mount_plan,
)
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
from app.md08_md06_observation_writer import BackupGuardSnapshot
from app.md08_md06_ops_refresh import refresh_projection_and_observation
from app.md08_path_contracts import container_layout
from app.md08_process_isolation import (
    C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD,
    DEFAULT_HARD_TIMEOUT_SECONDS,
    MAX_HARD_TIMEOUT_SECONDS,
)

MON = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
IMAGE = "sha256:" + ("b" * 64)
APPROVAL = "PILOT_1Y_005930_AAPL"


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)


def _seed_source(source: Path, *, recorded_at: datetime = MON) -> None:
    _write_json(
        source / "md06-schedule.json",
        {
            "enabled": True,
            "allow_new_token": False,
            "backend_image": "sha256:" + ("a" * 64),
        },
    )
    for market in ("KR", "US"):
        _write_json(
            source / f"md06-last-{market}.json",
            {
                "market": market,
                "recorded_at": recorded_at.isoformat(),
                "status": "COMPLETE",
                "counts": {
                    "attempts": 1,
                    "empty": 0,
                    "inserted": 1,
                    "unchanged": 0,
                },
            },
        )


def _usec(dt: datetime | None) -> str:
    return "0" if dt is None else str(int(dt.timestamp() * 1_000_000))


def _fake_show_factory(*, now: datetime, kr_next: datetime | None, us_next: datetime | None):
    return {
        "foliosentry-collect-kr.timer": {
            "Id": "foliosentry-collect-kr.timer",
            "ActiveState": "active",
            "SubState": "waiting",
            "UnitFileState": "enabled",
            "NextElapseUSecRealtime": _usec(kr_next),
            "NextElapseRealtime": "n/a",
        },
        "foliosentry-collect@KR.service": {
            "Id": "foliosentry-collect@KR.service",
            "ActiveState": "inactive",
            "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0",
            "NextElapseRealtime": "n/a",
        },
        "foliosentry-collect-us.timer": {
            "Id": "foliosentry-collect-us.timer",
            "ActiveState": "active",
            "SubState": "waiting",
            "UnitFileState": "enabled",
            "NextElapseUSecRealtime": _usec(us_next),
            "NextElapseRealtime": "n/a",
        },
        "foliosentry-collect@US.service": {
            "Id": "foliosentry-collect@US.service",
            "ActiveState": "inactive",
            "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0",
            "NextElapseRealtime": "n/a",
        },
        "foliosentry-backup.timer": {
            "Id": "foliosentry-backup.timer",
            "ActiveState": "inactive",
            "SubState": "dead",
            "UnitFileState": "disabled",
            "NextElapseUSecRealtime": _usec(now + timedelta(hours=12)),
            "NextElapseRealtime": "n/a",
        },
        "foliosentry-backup.service": {
            "Id": "foliosentry-backup.service",
            "ActiveState": "inactive",
            "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0",
            "NextElapseRealtime": "n/a",
        },
    }


def _replace_mount(mounts: MountPlan, **changes) -> MountPlan:
    fields = {
        "host_kis_shared": mounts.host_kis_shared,
        "host_md06_ro": mounts.host_md06_ro,
        "host_md08_progress": mounts.host_md08_progress,
        "host_kis_appkey": mounts.host_kis_appkey,
        "host_kis_appsecret": mounts.host_kis_appsecret,
        "container_kis_state": mounts.container_kis_state,
        "container_md06_ro": mounts.container_md06_ro,
        "container_md08_progress": mounts.container_md08_progress,
        "container_kis_appkey": mounts.container_kis_appkey,
        "container_kis_appsecret": mounts.container_kis_appsecret,
    }
    fields.update(changes)
    return MountPlan(**fields)


def _valid_md06_next_fires(*, after: datetime) -> tuple[datetime, datetime]:
    """Next Tue–Sat 07:00 local fires after ``after`` (MD06 timer contract)."""
    from app.md08_long_history_planner import md06_timer_fire_at

    def next_fire(market: str) -> datetime:
        zone = ZoneInfo("Asia/Seoul" if market == "KR" else "America/New_York")
        local = after.astimezone(zone)
        day = local.date()
        for _ in range(14):
            if day.weekday() in (1, 2, 3, 4, 5):
                candidate = md06_timer_fire_at(market, day)
                if candidate > after + timedelta(hours=3):
                    return candidate
            day = day + timedelta(days=1)
        raise AssertionError("no valid MD06 fire")

    return next_fire("KR"), next_fire("US")


def _seed_linked_ops(tmp_path: Path, *, now: datetime | None = None):
    clock = now if now is not None else MON
    source = _private_dir(tmp_path / "config")
    kis = _private_dir(tmp_path / "kis-shared")
    progress = _private_dir(tmp_path / "progress")
    projection = _private_dir(tmp_path / "state") / "md06-ro"
    appkey = tmp_path / "kis_appkey"
    appsecret = tmp_path / "kis_appsecret"
    appkey.write_bytes(b"synthetic-appkey")
    appsecret.write_bytes(b"synthetic-appsecret")
    os.chmod(appkey, 0o600)
    os.chmod(appsecret, 0o600)
    _seed_source(source, recorded_at=clock)
    kr_next, us_next = _valid_md06_next_fires(after=clock)
    table = _fake_show_factory(now=clock, kr_next=kr_next, us_next=us_next)

    def show(unit: str):
        return table[unit]

    linked = refresh_projection_and_observation(
        source_config_dir=source,
        projection_dir=projection,
        kis_shared_dir=kis,
        lock_root=kis,
        show=show,
        now=clock,
    )
    assert linked.observation.kr.clarity == "KNOWN"
    layout = container_layout()
    mounts = MountPlan(
        host_kis_shared=kis,
        host_md06_ro=projection,
        host_md08_progress=progress,
        host_kis_appkey=appkey,
        host_kis_appsecret=appsecret,
        container_kis_state=layout.kis_shared,
        container_md06_ro=layout.md06_ro,
        container_md08_progress=layout.md08_progress,
        container_kis_appkey=layout.kis_appkey,
        container_kis_appsecret=layout.kis_appsecret,
    )
    return mounts, linked, clock


def _quiet_backup(now: datetime) -> BackupGuardSnapshot:
    return BackupGuardSnapshot(
        timer_active=False,
        service_active=False,
        unit_file_state="disabled",
        next_fire_at=None,
        observed_at=now,
        clarity="KNOWN",
        imminent=False,
    )


def test_activation_constants_remain_blocked():
    assert MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is False
    assert MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED is True
    assert MD08C4B_DOCKER_EXEC_COLLECT_WINDOW_STILL_BLOCKED is True
    assert C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD is False
    with pytest.raises(OneshotError, match="MD08_C4B_OPS_LAUNCHER_BLOCKED"):
        assert_ops_launcher_allowed()


def test_harness_matrix_t1_t14():
    assert_harness_invariants()
    assert len(HARNESS_CASES) == 14
    assert "T1" in cloud_na_case_ids()
    assert "T2" in cloud_na_case_ids()
    assert "T6" in cloud_na_case_ids()
    assert "T4" in cloud_pass_case_ids()
    assert "T13" in cloud_pass_case_ids()
    lines = mini_pc_procedure_lines()
    assert any("T1–T14" in line or "T1-T14" in line for line in lines)


def test_validate_mount_plan_happy(tmp_path: Path):
    mounts, _linked, _now = _seed_linked_ops(tmp_path)
    assert validate_mount_plan(mounts) is mounts


def test_validate_mount_plan_before_mkdir_missing(tmp_path: Path):
    layout = container_layout()
    mounts = MountPlan(
        host_kis_shared=tmp_path / "missing-kis",
        host_md06_ro=tmp_path / "missing-ro",
        host_md08_progress=tmp_path / "missing-progress",
        host_kis_appkey=tmp_path / "missing-key",
        host_kis_appsecret=tmp_path / "missing-secret",
        container_kis_state=layout.kis_shared,
        container_md06_ro=layout.md06_ro,
        container_md08_progress=layout.md08_progress,
        container_kis_appkey=layout.kis_appkey,
        container_kis_appsecret=layout.kis_appsecret,
    )
    with pytest.raises(OneshotError, match="MD08_C4B_KIS_SHARED_MISSING"):
        validate_mount_plan(mounts)
    assert not (tmp_path / "missing-kis").exists()


def test_validate_mount_plan_rejects_forbidden_container(tmp_path: Path):
    mounts, _linked, _now = _seed_linked_ops(tmp_path)
    bad = _replace_mount(
        mounts, container_kis_state=Path("/run/foliosentry/kis-state"),
    )
    with pytest.raises(OneshotError, match="MD08_C4A_FORBIDDEN_PATH"):
        validate_mount_plan(bad)


def test_validate_mount_plan_rejects_progress_alias(tmp_path: Path):
    mounts, _linked, _now = _seed_linked_ops(tmp_path)
    bad = _replace_mount(mounts, host_md08_progress=mounts.host_kis_shared)
    with pytest.raises(OneshotError, match="MD08_C4B_PROGRESS_PATH_ALIAS"):
        validate_mount_plan(bad)


def test_linked_ops_snapshot_same_generation(tmp_path: Path):
    mounts, linked, now = _seed_linked_ops(tmp_path)
    snap = load_linked_ops_snapshot(
        projection_dir=mounts.host_md06_ro,
        kis_shared_dir=mounts.host_kis_shared,
        now=now,
    )
    assert snap.generation.generation_id == linked.projection.generation_id
    assert snap.schedule_payload
    assert snap.last_kr_payload
    digest = snapshot_digest(snap)
    assert len(digest) == 64


def test_linked_ops_snapshot_stale_obs_rejected(tmp_path: Path):
    mounts, _linked, now = _seed_linked_ops(tmp_path)
    with pytest.raises(OneshotError, match="MD08_C4B_OBS_STALE"):
        load_linked_ops_snapshot(
            projection_dir=mounts.host_md06_ro,
            kis_shared_dir=mounts.host_kis_shared,
            now=now + timedelta(hours=1),
        )


def test_linked_ops_generation_mismatch(tmp_path: Path):
    mounts, _linked, now = _seed_linked_ops(tmp_path)
    link_path = mounts.host_kis_shared / "md06-ops-link.json"
    data = json.loads(link_path.read_text(encoding="utf-8"))
    data["projection_generation_id"] = "not-real"
    link_path.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(link_path, 0o600)
    with pytest.raises(OneshotError, match="MD08_C4B_OPS_LINK_GENERATION_MISMATCH"):
        load_linked_ops_snapshot(
            projection_dir=mounts.host_md06_ro,
            kis_shared_dir=mounts.host_kis_shared,
            now=now,
        )


def test_run_budget_vs_md06_headroom():
    budget = estimate_run_budget_seconds(DEFAULT_HARD_TIMEOUT_SECONDS)
    assert budget < 120.0
    with pytest.raises(OneshotError, match="MD08_C4B_HARD_TIMEOUT_INVALID"):
        estimate_run_budget_seconds(MAX_HARD_TIMEOUT_SECONDS + 1)
    with pytest.raises(OneshotError, match="MD08_MD06_HEADROOM_INSUFFICIENT"):
        assert_md06_headroom_allows(
            now=MON,
            next_pressure_at=MON + timedelta(seconds=30),
            run_budget_seconds=60.0,
        )


def test_build_plan_and_docker_argv(tmp_path: Path):
    mounts, _linked, _now = _seed_linked_ops(tmp_path)
    plan = build_oneshot_launch_plan(
        image_digest=IMAGE,
        approval_id=APPROVAL,
        mounts=mounts,
        hard_timeout_seconds=60.0,
        uid=1000,
        gid=1000,
    )
    assert plan.restart == "no"
    assert plan.network_mode == "none"
    assert plan.read_only_rootfs is True
    assert plan.cap_drop == ("ALL",)
    assert plan.ops_execution_blocked is True
    assert plan.labels[LABEL_PROJECT] == "oneshot"
    assert plan.container_name.startswith(COLLECTOR_CONTAINER_NAME)
    argv = docker_run_argv(plan)
    blob = " ".join(argv)
    assert "docker.sock" not in blob
    assert "--network none" in blob or ("--network" in argv and "none" in argv)
    assert "--restart" in argv and "no" in argv
    assert "--read-only" in argv
    assert "--cap-drop" in argv and "ALL" in argv
    assert "app.md08_c4b_entrypoint" in blob
    assert f"/run/kis-state={mounts.host_kis_shared}" not in blob  # mount form differs
    assert str(mounts.host_kis_shared) in blob
    assert str(mounts.host_md06_ro) in blob
    assert "FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION=no" in blob


def test_docker_stop_rm_targets_oneshot_only():
    cmds = docker_stop_rm_argv(f"{COLLECTOR_CONTAINER_NAME}-abc123", stop_timeout=110)
    assert cmds[0][0:2] == ["docker", "stop"]
    assert cmds[1][0:3] == ["docker", "rm", "-f"]
    with pytest.raises(OneshotError, match="MD08_C4B_CONTAINER_NAME_INVALID"):
        docker_stop_rm_argv("foliosentry-prod-backend-1", stop_timeout=110)


def test_duplicate_run_lock(tmp_path: Path):
    mounts, _linked, _now = _seed_linked_ops(tmp_path)
    rid = new_run_id()
    lock = acquire_run_lock(mounts.host_md08_progress, rid)
    assert lock.exists()
    with pytest.raises(OneshotError, match="MD08_C4B_DUPLICATE_RUN_ACTIVE"):
        acquire_run_lock(mounts.host_md08_progress, rid)
    other = new_run_id()
    with pytest.raises(OneshotError, match="MD08_C4B_DUPLICATE_RUN_ACTIVE"):
        acquire_run_lock(mounts.host_md08_progress, other)
    release_run_lock(lock)
    lock2 = acquire_run_lock(mounts.host_md08_progress, other)
    release_run_lock(lock2)


def test_revalidate_pre_launch_and_backup_block(tmp_path: Path):
    mounts, _linked, now = _seed_linked_ops(tmp_path)
    plan = build_oneshot_launch_plan(
        image_digest=IMAGE,
        approval_id=APPROVAL,
        mounts=mounts,
        uid=1000,
        gid=1000,
    )
    snap = revalidate_pre_launch(
        mounts=mounts,
        now=now,
        backup=_quiet_backup(now),
        run_budget_seconds=plan.run_budget_seconds,
    )
    assert earliest_md06_pressure_at(snap) is not None
    blocked = BackupGuardSnapshot(
        timer_active=True,
        service_active=True,
        unit_file_state="enabled",
        next_fire_at=now + timedelta(minutes=1),
        observed_at=now,
        clarity="KNOWN",
        imminent=True,
    )
    with pytest.raises(OneshotError, match="MD08_C4B_BACKUP_BLOCKS_LAUNCH"):
        assert_backup_allows_launch(blocked)
    with pytest.raises(OneshotError, match="MD08_C4B_BACKUP_BLOCKS_LAUNCH"):
        revalidate_pre_launch(
            mounts=mounts,
            now=now,
            backup=blocked,
            run_budget_seconds=plan.run_budget_seconds,
        )


def test_synthetic_mix_forbidden_in_ops_env():
    with pytest.raises(OneshotError, match="MD08_C4B_SYNTHETIC_MIX_FORBIDDEN"):
        assert_ops_env_rejects_synthetic_mix(
            {"FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION": "yes"}
        )
    with pytest.raises(OneshotError, match="MD08_C4B_SYNTHETIC_MIX_FORBIDDEN"):
        assert_ops_env_rejects_synthetic_mix(
            {"FOLIOSENTRY_MD08_C3_SYNTHETIC_WALL_CLOCK": "2026-12-01T00:00:00+00:00"}
        )
    assert_ops_env_rejects_synthetic_mix({})


def test_entrypoint_rejects_synthetic_without_harness_flag(tmp_path: Path, monkeypatch):
    from app import md08_c4b_entrypoint as entry

    monkeypatch.setenv("FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION", "yes")
    code = entry.main([
        "--confirm-owner-command",
        "--approval-id", APPROVAL,
        "--hard-timeout-seconds", "5",
    ])
    assert code == 1


def test_entrypoint_rejects_root(monkeypatch):
    from app import md08_c4b_entrypoint as entry

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    code = entry.main([
        "--confirm-owner-command",
        "--approval-id", APPROVAL,
    ])
    assert code == 2


def test_compose_and_dockerfile_contracts():
    root = Path(__file__).resolve().parents[2]
    compose = (root / "compose.md08c4b.yml").read_text(encoding="utf-8")
    assert "restart: \"no\"" in compose
    assert "network_mode: \"none\"" in compose
    assert "cap_drop:" in compose
    assert "no-new-privileges:true" in compose
    assert "read_only: true" in compose
    assert "docker.sock" not in compose
    assert "/run/kis-state" in compose
    assert "/run/md06-ro" in compose
    assert "/run/md08-progress" in compose
    assert "profiles:" in compose and "md08c4b-oneshot" in compose
    # Backend progress remains RO in C4-A overlay.
    md08 = (root / "compose.md08.yml").read_text(encoding="utf-8")
    assert "read_only: true" in md08
    assert "target: /run/md08-progress" in md08
    dockerfile = (root / "backend/Dockerfile.md08c4b").read_text(encoding="utf-8")
    assert "app.md08_c4b_entrypoint" in dockerfile
    assert "USER 1000:1000" in dockerfile


def test_wrapper_collect_window_still_blocked():
    root = Path(__file__).resolve().parents[2]
    text = (root / "scripts/run-md08-long-history.py").read_text(encoding="utf-8")
    assert "MD08_C4A_COLLECT_WINDOW_BLOCKED_UNTIL_C4B" in text
    launcher = (root / "scripts/run-md08-oneshot-collector.py").read_text(encoding="utf-8")
    assert "MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED" in launcher
    assert "assert_ops_launcher_allowed" in launcher


def test_host_launcher_print_argv_only(tmp_path: Path):
    # Seed with wall clock so generation freshness matches launcher now().
    mounts, _linked, _now = _seed_linked_ops(
        tmp_path, now=datetime.now(timezone.utc),
    )
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts/run-md08-oneshot-collector.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--confirm-owner-command",
            "--approval-id", APPROVAL,
            "--image-digest", IMAGE,
            "--kis-shared", str(mounts.host_kis_shared),
            "--md06-ro", str(mounts.host_md06_ro),
            "--progress", str(mounts.host_md08_progress),
            "--appkey", str(mounts.host_kis_appkey),
            "--appsecret", str(mounts.host_kis_appsecret),
            "--print-argv-only",
        ],
        cwd=str(root),
        text=True,
        capture_output=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(root / "backend")},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "MD08C4B_STATUS=ARGV_ONLY_NO_EXEC" in proc.stdout
    assert "MD08C4B_DOCKER_ARGV=" in proc.stdout
    assert "docker.sock" not in proc.stdout


def test_host_launcher_execute_still_blocked(tmp_path: Path):
    mounts, _linked, _now = _seed_linked_ops(
        tmp_path, now=datetime.now(timezone.utc),
    )
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts/run-md08-oneshot-collector.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--confirm-owner-command",
            "--approval-id", APPROVAL,
            "--image-digest", IMAGE,
            "--kis-shared", str(mounts.host_kis_shared),
            "--md06-ro", str(mounts.host_md06_ro),
            "--progress", str(mounts.host_md08_progress),
            "--appkey", str(mounts.host_kis_appkey),
            "--appsecret", str(mounts.host_kis_appsecret),
            "--allow-execute",
        ],
        cwd=str(root),
        text=True,
        capture_output=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(root / "backend")},
    )
    assert proc.returncode == 1
    assert "MD08_C4B_OPS_LAUNCHER_BLOCKED" in proc.stdout


def test_docker_ps_filter_labels():
    argv = docker_ps_label_filter_argv()
    assert f"label={LABEL_PROJECT}=oneshot" in " ".join(argv)
    rid = new_run_id()
    argv2 = docker_ps_label_filter_argv(run_id=rid)
    assert f"label={LABEL_RUN_ID}={rid}" in " ".join(argv2)


def test_docs_exist():
    root = Path(__file__).resolve().parents[2]
    doc = root / "docs/MD08C4B_ONESHOT_COLLECTOR.md"
    assert doc.is_file()
    text = doc.read_text(encoding="utf-8")
    assert "MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED" in text
    assert "T1" in text and "T14" in text
    assert "MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False" in text
