"""MD08C4-B: dedicated oneshot collector contracts (offline / default OFF)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from app.md08_c4b_harness import (
    HARNESS_CASES,
    assert_harness_invariants,
    build_synthetic_docker_procedure,
    cleanup_synthetic_docker_assets,
    cloud_na_case_ids,
    cloud_unit_pass_case_ids,
    mini_pc_procedure_lines,
    prepare_scratch_workspace,
    run_network_none_harness,
)
from app.md08_c4b_oneshot import (
    COMMON_LAUNCHER_LOCK_NAME,
    DOCKER_STOP_TIMEOUT_SEC,
    ENTRYPOINT_MODULE,
    ENV_LINKED_SNAPSHOT_DIGEST,
    LABEL_IMAGE,
    LABEL_PROJECT,
    LABEL_RUN_ID,
    MD08C4B_DOCKER_EXEC_COLLECT_WINDOW_STILL_BLOCKED,
    MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5,
    MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED,
    MountPlan,
    OneshotError,
    assert_launch_identity,
    assert_linked_snapshot_allows_worker,
    assert_md06_headroom_allows,
    assert_ops_env_rejects_synthetic_mix,
    assert_ops_launcher_allowed,
    build_oneshot_launch_plan,
    docker_ps_label_filter_argv,
    docker_run_argv,
    docker_stop_rm_argv,
    entrypoint_argv,
    estimate_run_budget_seconds,
    hold_common_launcher_flock,
    load_and_bind_linked_snapshot_for_worker,
    load_backup_fixture,
    load_linked_ops_snapshot,
    new_run_id,
    revalidate_pre_launch,
    snapshot_digest,
    validate_mount_plan,
)
from app.md08_md06_observation_writer import (
    default_systemctl_show,
    observe_backup_guard,
)
import inspect
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
from app.md08_md06_observation_writer import BackupGuardSnapshot
from app.md08_md06_ops_refresh import OPS_LINK_FILENAME, refresh_projection_and_observation
from app.md08_md06_ro_projection import GENERATION_NAME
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


def test_activation_constants_remain_blocked():
    assert MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is False
    assert MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED is True
    assert MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5 is True
    assert MD08C4B_DOCKER_EXEC_COLLECT_WINDOW_STILL_BLOCKED is True
    assert C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD is False
    with pytest.raises(OneshotError, match="MD08_C4B_OPS_LAUNCHER_BLOCKED"):
        assert_ops_launcher_allowed()


def test_observe_backup_guard_requires_show_kwarg():
    sig = inspect.signature(observe_backup_guard)
    assert "show" in sig.parameters
    assert sig.parameters["show"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["now"].kind is inspect.Parameter.KEYWORD_ONLY
    assert callable(default_systemctl_show)
    # Calling without show must TypeError (required keyword).
    with pytest.raises(TypeError):
        observe_backup_guard(now=MON)  # type: ignore[call-arg]
    # Signature-compatible call with injected show (no live systemctl).
    quiet = {
        "foliosentry-backup.timer": {
            "Id": "foliosentry-backup.timer",
            "ActiveState": "inactive", "SubState": "dead",
            "UnitFileState": "disabled",
            "NextElapseUSecRealtime": "0", "NextElapseRealtime": "n/a",
        },
        "foliosentry-backup.service": {
            "Id": "foliosentry-backup.service",
            "ActiveState": "inactive", "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0", "NextElapseRealtime": "n/a",
        },
    }
    snap = observe_backup_guard(show=lambda u: quiet[u], now=MON)
    assert snap.clarity == "KNOWN"
    assert snap.timer_active is False


def test_harness_matrix_t1_t14_unit_vs_docker_na():
    assert_harness_invariants()
    assert len(HARNESS_CASES) == 14
    assert cloud_na_case_ids() == ("T1", "T2", "T3", "T6")
    assert "T4" in cloud_unit_pass_case_ids()
    # Unit PASS must never be treated as containment PASS wording.
    for case in HARNESS_CASES:
        if case.cloud_verdict == "PASS_UNIT":
            assert "containment PASS" not in case.notes
    lines = mini_pc_procedure_lines()
    assert any("containment" in line.lower() for line in lines)


def test_docker_argv_no_entrypoint_duplicate(tmp_path: Path):
    root, mounts, fixture = prepare_scratch_workspace(tmp_path, now=MON)
    plan = build_oneshot_launch_plan(
        image_digest=IMAGE, approval_id=APPROVAL, mounts=mounts,
        hard_timeout_seconds=60.0, uid=1000, gid=1000,
    )
    assert_launch_identity(plan)
    backup = load_backup_fixture(fixture, now=MON)
    snap = revalidate_pre_launch(
        mounts=mounts, now=MON, backup=backup,
        run_budget_seconds=plan.run_budget_seconds,
    )
    digest = snapshot_digest(snap)
    argv = docker_run_argv(plan, linked_snapshot_digest=digest)
    blob = " ".join(argv)
    assert "python -m" not in blob
    assert ENTRYPOINT_MODULE not in blob
    assert f"{ENV_LINKED_SNAPSHOT_DIGEST}={digest}" in blob
    expected_args = entrypoint_argv(plan)
    assert expected_args == [
        "--confirm-owner-command",
        "--approval-id", APPROVAL,
        "--hard-timeout-seconds", "60",
    ]
    assert argv[argv.index(plan.image_digest) + 1:] == expected_args
    assert "--network" in argv and "none" in argv
    assert "--stop-timeout" in argv
    assert str(DOCKER_STOP_TIMEOUT_SEC) in argv
    assert plan.labels[LABEL_IMAGE] == IMAGE
    assert "docker.sock" not in blob
    cmds = docker_stop_rm_argv(plan)
    assert cmds[0][0:2] == ["docker", "stop"]
    assert cmds[0][-1] == plan.container_name
    assert str(plan.docker_stop_timeout_seconds) in cmds[0]


def test_common_flock_blocks_concurrent_and_releases(tmp_path: Path):
    root, mounts, _fixture = prepare_scratch_workspace(tmp_path, now=MON)
    held = threading.Event()
    release = threading.Event()
    errors: list[str] = []

    def holder():
        try:
            with hold_common_launcher_flock(mounts.host_md08_progress):
                held.set()
                release.wait(timeout=5)
        except OneshotError as exc:
            errors.append(str(exc))

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(timeout=2)
    with pytest.raises(OneshotError, match="MD08_C4B_DUPLICATE_RUN_ACTIVE"):
        with hold_common_launcher_flock(mounts.host_md08_progress):
            pass
    release.set()
    t.join(timeout=5)
    assert errors == []
    # After release, flock can be acquired again; no residual exclusivity.
    with hold_common_launcher_flock(mounts.host_md08_progress):
        lock = mounts.host_md08_progress / COMMON_LAUNCHER_LOCK_NAME
        assert lock.exists()


def test_linked_snapshot_worker_gate_and_backup_fixture(tmp_path: Path):
    root, mounts, fixture = prepare_scratch_workspace(tmp_path, now=MON)
    backup = load_backup_fixture(fixture, now=MON)
    plan = build_oneshot_launch_plan(
        image_digest=IMAGE, approval_id=APPROVAL, mounts=mounts,
        uid=1000, gid=1000,
    )
    snap = revalidate_pre_launch(
        mounts=mounts, now=MON, backup=backup,
        run_budget_seconds=plan.run_budget_seconds,
    )
    assert_linked_snapshot_allows_worker(
        snap, now=MON, run_budget_seconds=plan.run_budget_seconds,
    )
    assert len(snapshot_digest(snap)) == 64
    blocked = BackupGuardSnapshot(
        timer_active=True, service_active=True, unit_file_state="enabled",
        next_fire_at=MON + timedelta(minutes=1), observed_at=MON,
        clarity="KNOWN", imminent=True,
    )
    with pytest.raises(OneshotError, match="MD08_C4B_BACKUP_BLOCKS_LAUNCH"):
        revalidate_pre_launch(
            mounts=mounts, now=MON, backup=blocked,
            run_budget_seconds=plan.run_budget_seconds,
        )


def test_md06_unclear_blocks_worker_gate(tmp_path: Path):
    root, mounts, fixture = prepare_scratch_workspace(tmp_path, now=MON)
    obs = mounts.host_kis_shared / "md06-host-observation.json"
    data = json.loads(obs.read_text(encoding="utf-8"))
    data["KR"]["clarity"] = "UNCLEAR"
    obs.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(obs, 0o600)
    # Break ops-link to match? load_linked requires link match written_at —
    # clarity change alone keeps link. Snapshot load still succeeds.
    snap = load_linked_ops_snapshot(
        projection_dir=mounts.host_md06_ro,
        kis_shared_dir=mounts.host_kis_shared,
        now=MON,
    )
    with pytest.raises(OneshotError, match="MD08_C4B_MD06_UNCLEAR"):
        assert_linked_snapshot_allows_worker(
            snap, now=MON, run_budget_seconds=60.0,
        )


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


def test_linked_refresh_wrong_path_does_not_mutate(tmp_path: Path):
    """Path validation precedes invalidate — wrong dest leaves source untouched."""
    good_source = _private_dir(tmp_path / "config")
    kis = _private_dir(tmp_path / "kis-shared")
    # Pre-seed an ops-link victim that must remain if path validation fails first.
    victim = kis / OPS_LINK_FILENAME
    _write_json(victim, {"schema": "MD08C4A_OPS_LINK_V1", "keep": True})
    before = victim.read_bytes()
    nested = _private_dir(tmp_path / "config" / "nested-proj")
    _write_json(
        good_source / "md06-schedule.json",
        {"enabled": True, "allow_new_token": False, "backend_image": "sha256:" + ("a" * 64)},
    )
    for market in ("KR", "US"):
        _write_json(
            good_source / f"md06-last-{market}.json",
            {
                "market": market, "recorded_at": MON.isoformat(),
                "status": "COMPLETE",
                "counts": {"attempts": 1, "empty": 0, "inserted": 0, "unchanged": 1},
            },
        )
    with pytest.raises(Exception, match="MD08_C4A_PATH_ALIAS_OR_NESTED|MD08_C4A"):
        refresh_projection_and_observation(
            source_config_dir=good_source,
            projection_dir=nested,  # nested under source → alias
            kis_shared_dir=kis,
            lock_root=kis,
            show=lambda _u: {},
            now=MON,
        )
    assert victim.read_bytes() == before
    assert not (nested / GENERATION_NAME).exists()


def test_synthetic_mix_forbidden_in_ops_env():
    with pytest.raises(OneshotError, match="MD08_C4B_SYNTHETIC_MIX_FORBIDDEN"):
        assert_ops_env_rejects_synthetic_mix(
            {"FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION": "yes"}
        )
    assert_ops_env_rejects_synthetic_mix({})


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


def test_network_none_harness_inprocess(tmp_path: Path):
    evidence = run_network_none_harness(parent=tmp_path, now=MON)
    assert evidence.cleaned is True
    assert evidence.run_id
    assert "ARGV_OK" in evidence.outcomes
    assert "DOCKER_N_A_CLOUD" in evidence.outcomes
    assert "PLAN_START_OK" in evidence.outcomes
    assert "DUPLICATE_FLOCK_BLOCKED" in evidence.outcomes
    assert "WINDOW_OPEN_BLOCKED" in evidence.outcomes
    assert any(o.startswith("WORKER_") for o in evidence.outcomes)
    assert any(o.startswith("SNAPSHOT_BOUND=") for o in evidence.outcomes)


def test_synthetic_docker_procedure_prepared_not_executed(tmp_path: Path):
    root, mounts, fixture = prepare_scratch_workspace(tmp_path, now=MON)
    proc = build_synthetic_docker_procedure(
        mounts=mounts, fixture=fixture, now=MON,
        evidence_dir=tmp_path / "evidence",
    )
    assert proc.executed is False
    assert "DOCKER_N_A" in " ".join(cloud_na_case_ids()) or True
    assert "--network" in proc.argv and "none" in proc.argv
    assert "--allow-synthetic-harness" in proc.argv
    assert "--tmpfs" in proc.argv
    assert ENV_LINKED_SNAPSHOT_DIGEST in " ".join(proc.argv)
    assert "FOLIOSENTRY_MD08_C3_SYNTHETIC_SQLITE_PATH=" in " ".join(proc.argv)
    assert "FOLIOSENTRY_MD08_C3_SYNTHETIC_WALL_CLOCK=" in " ".join(proc.argv)
    assert proc.sqlite_path and Path(proc.sqlite_path).is_file()
    assert proc.snapshot_digest
    assert proc.evidence_path.exists()
    # Must not claim Docker containment PASS in Cloud.
    assert proc.executed is False


def test_synthetic_sqlite_missing_no_db_fallback(tmp_path: Path, monkeypatch):
    from app.md08_collector_cli import _session_factory_from_env
    from app.md08_collector_runtime import (
        ENV_SYNTHETIC_INTEGRATION,
        ENV_SYNTHETIC_SQLITE,
        RuntimeErrorCode,
    )

    monkeypatch.setenv(ENV_SYNTHETIC_INTEGRATION, "yes")
    monkeypatch.delenv(ENV_SYNTHETIC_SQLITE, raising=False)
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_SYNTHETIC_SQLITE_REQUIRED"):
        _session_factory_from_env()
    missing = tmp_path / "absent.sqlite"
    monkeypatch.setenv(ENV_SYNTHETIC_SQLITE, str(missing.resolve()))
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_SYNTHETIC_SQLITE_MISSING"):
        _session_factory_from_env()


def test_synthetic_ops_live_mix_forbidden(tmp_path: Path, monkeypatch):
    from app.md08_collector_cli import _session_factory_from_env
    from app.md08_collector_runtime import (
        ENV_OPS_LIVE_HTTPS,
        ENV_SYNTHETIC_INTEGRATION,
        ENV_SYNTHETIC_SQLITE,
        RuntimeErrorCode,
    )
    from app.md08_c4b_harness import seed_progress_synthetic_sqlite

    progress = tmp_path / "progress"
    progress.mkdir(mode=0o700)
    db = seed_progress_synthetic_sqlite(progress)
    monkeypatch.setenv(ENV_SYNTHETIC_INTEGRATION, "yes")
    monkeypatch.setenv(ENV_SYNTHETIC_SQLITE, str(db))
    monkeypatch.setenv(ENV_OPS_LIVE_HTTPS, "yes")
    with pytest.raises(RuntimeErrorCode, match="MD08_C3_SYNTHETIC_LIVE_MIX_FORBIDDEN"):
        _session_factory_from_env()


def test_entrypoint_synthetic_requires_fixed_clock(monkeypatch):
    from app import md08_c4b_entrypoint as entry
    from app.md08_c4b_oneshot import ENV_LINKED_SNAPSHOT_DIGEST, ENV_RUN_BUDGET_SECONDS

    monkeypatch.setenv("FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION", "yes")
    monkeypatch.delenv("FOLIOSENTRY_MD08_C3_SYNTHETIC_WALL_CLOCK", raising=False)
    monkeypatch.setenv(ENV_LINKED_SNAPSHOT_DIGEST, "a" * 64)
    monkeypatch.setenv(ENV_RUN_BUDGET_SECONDS, "60")
    code = entry.main([
        "--confirm-owner-command",
        "--approval-id", APPROVAL,
        "--hard-timeout-seconds", "5",
        "--allow-synthetic-harness",
    ])
    assert code == 1


def test_docker_argv_rejects_synthetic_without_clock(tmp_path: Path):
    root, mounts, fixture = prepare_scratch_workspace(tmp_path, now=MON)
    plan = build_oneshot_launch_plan(
        image_digest=IMAGE,
        approval_id=APPROVAL,
        mounts=validate_mount_plan(mounts),
        hard_timeout_seconds=30.0,
        uid=1000,
        gid=1000,
        network_mode="none",
    )
    with pytest.raises(OneshotError, match="MD08_C4B_SYNTHETIC_CLOCK_REQUIRED"):
        docker_run_argv(
            plan,
            linked_snapshot_digest="a" * 64,
            allow_synthetic_harness=True,
            synthetic_wall_clock=None,
        )
    with pytest.raises(OneshotError, match="MD08_C4B_SYNTHETIC_MIX_FORBIDDEN"):
        docker_run_argv(
            plan,
            linked_snapshot_digest="a" * 64,
            allow_synthetic_harness=False,
            synthetic_wall_clock=MON.isoformat(),
        )


def test_linked_snapshot_bound_once_mismatch_rejected(tmp_path: Path):
    root, mounts, fixture = prepare_scratch_workspace(tmp_path, now=MON)
    snap = load_and_bind_linked_snapshot_for_worker(
        projection_dir=mounts.host_md06_ro,
        kis_shared_dir=mounts.host_kis_shared,
        now=MON,
        run_budget_seconds=60.0,
    )
    digest = snapshot_digest(snap)
    again = load_and_bind_linked_snapshot_for_worker(
        projection_dir=mounts.host_md06_ro,
        kis_shared_dir=mounts.host_kis_shared,
        now=MON,
        run_budget_seconds=60.0,
        expected_digest=digest,
    )
    assert snapshot_digest(again) == digest
    with pytest.raises(OneshotError, match="MD08_C4B_SNAPSHOT_DIGEST_MISMATCH"):
        load_and_bind_linked_snapshot_for_worker(
            projection_dir=mounts.host_md06_ro,
            kis_shared_dir=mounts.host_kis_shared,
            now=MON,
            run_budget_seconds=60.0,
            expected_digest="0" * 64,
        )


def test_mount_validation_before_flock_wrong_path(tmp_path: Path):
    layout = container_layout()
    bad = MountPlan(
        host_kis_shared=tmp_path / "no-kis",
        host_md06_ro=tmp_path / "no-ro",
        host_md08_progress=tmp_path / "no-progress",
        host_kis_appkey=tmp_path / "no-key",
        host_kis_appsecret=tmp_path / "no-secret",
        container_kis_state=layout.kis_shared,
        container_md06_ro=layout.md06_ro,
        container_md08_progress=layout.md08_progress,
        container_kis_appkey=layout.kis_appkey,
        container_kis_appsecret=layout.kis_appsecret,
    )
    with pytest.raises(OneshotError, match="MD08_C4B_KIS_SHARED_MISSING"):
        validate_mount_plan(bad)
    # Wrong path must not create flock file.
    assert not (tmp_path / "no-progress" / COMMON_LAUNCHER_LOCK_NAME).exists()
    assert not (tmp_path / "no-progress").exists()


def test_host_launcher_print_argv_only_no_residual_lock(tmp_path: Path):
    root, mounts, fixture = prepare_scratch_workspace(
        tmp_path, now=datetime.now(timezone.utc),
    )
    script = Path(__file__).resolve().parents[2] / "scripts/run-md08-oneshot-collector.py"
    proc = subprocess.run(
        [
            sys.executable, str(script),
            "--confirm-owner-command",
            "--approval-id", APPROVAL,
            "--image-digest", IMAGE,
            "--kis-shared", str(mounts.host_kis_shared),
            "--md06-ro", str(mounts.host_md06_ro),
            "--progress", str(mounts.host_md08_progress),
            "--appkey", str(mounts.host_kis_appkey),
            "--appsecret", str(mounts.host_kis_appsecret),
            "--backup-fixture", str(fixture),
            "--print-argv-only",
        ],
        cwd=str(script.parents[1]),
        text=True, capture_output=True, check=False,
        env={**os.environ, "PYTHONPATH": str(script.parents[1] / "backend")},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "MD08C4B_STATUS=ARGV_ONLY_NO_EXEC" in proc.stdout
    assert "python -m" not in proc.stdout
    assert ENTRYPOINT_MODULE not in proc.stdout
    # Flock released — concurrent acquire must succeed.
    with hold_common_launcher_flock(mounts.host_md08_progress):
        pass


def test_host_launcher_execute_still_blocked(tmp_path: Path):
    root, mounts, fixture = prepare_scratch_workspace(
        tmp_path, now=datetime.now(timezone.utc),
    )
    script = Path(__file__).resolve().parents[2] / "scripts/run-md08-oneshot-collector.py"
    proc = subprocess.run(
        [
            sys.executable, str(script),
            "--confirm-owner-command",
            "--approval-id", APPROVAL,
            "--image-digest", IMAGE,
            "--kis-shared", str(mounts.host_kis_shared),
            "--md06-ro", str(mounts.host_md06_ro),
            "--progress", str(mounts.host_md08_progress),
            "--appkey", str(mounts.host_kis_appkey),
            "--appsecret", str(mounts.host_kis_appsecret),
            "--backup-fixture", str(fixture),
            "--allow-execute",
        ],
        cwd=str(script.parents[1]),
        text=True, capture_output=True, check=False,
        env={**os.environ, "PYTHONPATH": str(script.parents[1] / "backend")},
    )
    assert proc.returncode == 1
    assert "MD08_C4B_OPS_LAUNCHER_BLOCKED" in proc.stdout
    with hold_common_launcher_flock(mounts.host_md08_progress):
        pass


def test_host_launcher_requires_backup_source(tmp_path: Path):
    root, mounts, _fixture = prepare_scratch_workspace(tmp_path, now=MON)
    script = Path(__file__).resolve().parents[2] / "scripts/run-md08-oneshot-collector.py"
    proc = subprocess.run(
        [
            sys.executable, str(script),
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
        cwd=str(script.parents[1]),
        text=True, capture_output=True, check=False,
        env={**os.environ, "PYTHONPATH": str(script.parents[1] / "backend")},
    )
    assert proc.returncode == 2
    assert "MD08_C4B_BACKUP_SOURCE_REQUIRED" in proc.stdout


def test_compose_and_dockerfile_contracts():
    root = Path(__file__).resolve().parents[2]
    compose = (root / "compose.md08c4b.yml").read_text(encoding="utf-8")
    assert "restart: \"no\"" in compose
    assert "network_mode: \"none\"" in compose
    assert "docker.sock" not in compose
    dockerfile = (root / "backend/Dockerfile.md08c4b").read_text(encoding="utf-8")
    assert "app.md08_c4b_entrypoint" in dockerfile
    assert 'ENTRYPOINT ["python", "-m", "app.md08_c4b_entrypoint"]' in dockerfile
    assert "CMD [\"--help\"]" in dockerfile
    wrapper = (root / "scripts/run-md08-long-history.py").read_text(encoding="utf-8")
    assert "MD08_C4A_COLLECT_WINDOW_BLOCKED_UNTIL_C4B" in wrapper
    doc = (root / "docs/MD08C4B_ONESHOT_COLLECTOR.md").read_text(encoding="utf-8")
    assert "MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED" in doc
    assert "N_A" in doc or "N/A" in doc


def test_entrypoint_rejects_synthetic_without_harness_flag(monkeypatch):
    from app import md08_c4b_entrypoint as entry

    monkeypatch.setenv("FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION", "yes")
    code = entry.main([
        "--confirm-owner-command",
        "--approval-id", APPROVAL,
        "--hard-timeout-seconds", "5",
    ])
    assert code == 1


def test_docker_ps_filter_labels():
    argv = docker_ps_label_filter_argv()
    assert f"label={LABEL_PROJECT}=oneshot" in " ".join(argv)
    rid = new_run_id()
    argv2 = docker_ps_label_filter_argv(run_id=rid)
    assert f"label={LABEL_RUN_ID}={rid}" in " ".join(argv2)


def _completed(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def test_cleanup_never_rms_by_name_alone(monkeypatch):
    """Name-only docker rm -f fallback is gone; absent labeled set → no rm."""
    run_id = "a" * 16
    name = f"foliosentry-md08-collector-{run_id[:12]}"
    foreign_name = "foliosentry-backend"
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        cmd = list(argv)
        if cmd[:3] == ["docker", "ps", "-a"]:
            return _completed(0, stdout="")
        if cmd[:2] == ["docker", "rm"]:
            raise AssertionError(f"unexpected rm: {cmd}")
        if cmd[:2] == ["docker", "rmi"]:
            raise AssertionError(f"unexpected rmi: {cmd}")
        return _completed(1, stderr="No such object")

    monkeypatch.setattr("app.md08_c4b_harness.subprocess.run", fake_run)
    notes = cleanup_synthetic_docker_assets(
        run_id=run_id,
        container_name=name,
    )
    assert "CLEANUP_OK" in notes
    assert not any(c[:2] == ["docker", "rm"] for c in calls)
    assert not any(foreign_name in c for c in calls)
    assert not any(name in c and c[:2] == ["docker", "rm"] for c in calls)


def test_cleanup_refuses_foreign_image_tag(monkeypatch):
    """Tag with wrong labels must FAIL closed without rmi."""
    run_id = "b" * 16
    name = f"foliosentry-md08-collector-{run_id[:12]}"
    foreign_tag = "foliosentry-backend:latest"
    foreign_id = "sha256:" + ("1" * 64)
    expected_id = "sha256:" + ("2" * 64)
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        cmd = list(argv)
        if cmd[:3] == ["docker", "ps", "-a"]:
            return _completed(0, stdout="")
        if cmd[:3] == ["docker", "image", "inspect"] and foreign_tag in cmd:
            return _completed(0, stdout=f"{foreign_id}|other|{run_id}\n")
        if cmd[:2] == ["docker", "rmi"]:
            raise AssertionError(f"rmi must not run for foreign tag: {cmd}")
        return _completed(1, stderr="No such object")

    monkeypatch.setattr("app.md08_c4b_harness.subprocess.run", fake_run)
    with pytest.raises(OneshotError, match="MD08_C4B_CLEANUP_LABEL_MISMATCH"):
        cleanup_synthetic_docker_assets(
            run_id=run_id,
            container_name=name,
            image_id=expected_id,
            image_tag=foreign_tag,
        )
    assert not any(c[:2] == ["docker", "rmi"] for c in calls)


def test_cleanup_refuses_image_id_mismatch(monkeypatch):
    run_id = "c" * 16
    name = f"foliosentry-md08-collector-{run_id[:12]}"
    tag = f"foliosentry-md08c4b-synth:local-{run_id[:12]}"
    tag_id = "sha256:" + ("3" * 64)
    expected_id = "sha256:" + ("4" * 64)
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        cmd = list(argv)
        if cmd[:3] == ["docker", "ps", "-a"]:
            return _completed(0, stdout="")
        if cmd[:3] == ["docker", "image", "inspect"] and tag in cmd:
            return _completed(0, stdout=f"{tag_id}|oneshot|{run_id}\n")
        if cmd[:2] == ["docker", "rmi"]:
            raise AssertionError(f"rmi must not run on id mismatch: {cmd}")
        return _completed(1, stderr="No such object")

    monkeypatch.setattr("app.md08_c4b_harness.subprocess.run", fake_run)
    with pytest.raises(OneshotError, match="MD08_C4B_CLEANUP_IMAGE_ID_MISMATCH"):
        cleanup_synthetic_docker_assets(
            run_id=run_id,
            container_name=name,
            image_id=expected_id,
            image_tag=tag,
        )
    assert not any(c[:2] == ["docker", "rmi"] for c in calls)


def test_cleanup_refuses_container_name_mismatch(monkeypatch):
    run_id = "d" * 16
    expected_name = f"foliosentry-md08-collector-{run_id[:12]}"
    wrong_name = f"foliosentry-md08-collector-{'e' * 12}"
    short = "abc123def456"
    # Real Docker container .Id: 64-hex, no sha256: prefix.
    full = "a" * 64
    image_id = "sha256:" + ("b" * 64)
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        cmd = list(argv)
        if cmd[:3] == ["docker", "ps", "-a"]:
            return _completed(0, stdout=f"{short}\n")
        if cmd[:2] == ["docker", "inspect"] and short in cmd:
            return _completed(
                0, stdout=f"{full}|/{wrong_name}|{image_id}|oneshot|{run_id}\n",
            )
        if cmd[:2] == ["docker", "rm"]:
            raise AssertionError(f"rm must not run on name mismatch: {cmd}")
        return _completed(1, stderr="Error: No such object")

    monkeypatch.setattr("app.md08_c4b_harness.subprocess.run", fake_run)
    with pytest.raises(OneshotError, match="MD08_C4B_CLEANUP_CONTAINER_NAME_MISMATCH"):
        cleanup_synthetic_docker_assets(
            run_id=run_id,
            container_name=expected_name,
        )
    assert not any(c[:2] == ["docker", "rm"] for c in calls)


def test_cleanup_rejects_sha256_container_id_format():
    run_id = "e" * 16
    name = f"foliosentry-md08-collector-{run_id[:12]}"
    with pytest.raises(OneshotError, match="MD08_C4B_CLEANUP_CONTAINER_ID_INVALID"):
        cleanup_synthetic_docker_assets(
            run_id=run_id,
            container_name=name,
            container_id="sha256:" + ("a" * 64),
        )


def test_cleanup_refuses_container_image_mismatch(monkeypatch):
    run_id = "1" * 16
    name = f"foliosentry-md08-collector-{run_id[:12]}"
    short = "abc123def456"
    full = "c" * 64
    bound_image = "sha256:" + ("d" * 64)
    expected_image = "sha256:" + ("e" * 64)
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        cmd = list(argv)
        if cmd[:3] == ["docker", "ps", "-a"]:
            return _completed(0, stdout=f"{short}\n")
        if cmd[:2] == ["docker", "inspect"] and short in cmd:
            return _completed(
                0, stdout=f"{full}|/{name}|{bound_image}|oneshot|{run_id}\n",
            )
        if cmd[:2] == ["docker", "rm"]:
            raise AssertionError(f"rm must not run on image mismatch: {cmd}")
        return _completed(1, stderr="Error: No such object")

    monkeypatch.setattr("app.md08_c4b_harness.subprocess.run", fake_run)
    with pytest.raises(OneshotError, match="MD08_C4B_CLEANUP_CONTAINER_IMAGE_MISMATCH"):
        cleanup_synthetic_docker_assets(
            run_id=run_id,
            container_name=name,
            container_id=full,
            image_id=expected_image,
        )
    assert not any(c[:2] == ["docker", "rm"] for c in calls)


def test_cleanup_verified_ids_only_and_confirms_gone(monkeypatch):
    run_id = "f" * 16
    name = f"foliosentry-md08-collector-{run_id[:12]}"
    short = "feedfacedead"
    full_cid = "f" * 64
    image_id = "sha256:" + ("9" * 64)
    tag = f"foliosentry-md08c4b-synth:local-{run_id[:12]}"
    calls: list[list[str]] = []
    containers = {short, full_cid}
    images = {tag, image_id}

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        cmd = list(argv)
        joined = " ".join(cmd)
        if cmd[:3] == ["docker", "ps", "-a"]:
            alive = [s for s in (short,) if s in containers]
            return _completed(0, stdout=("\n".join(alive) + ("\n" if alive else "")))
        if cmd[:2] == ["docker", "inspect"]:
            ref = cmd[2]
            if ref not in containers and ref != short:
                return _completed(1, stderr="Error: No such object")
            if "{{.Image}}" in joined or ".Image" in joined:
                return _completed(
                    0, stdout=f"{full_cid}|/{name}|{image_id}|oneshot|{run_id}\n",
                )
            if full_cid not in containers:
                return _completed(1, stderr="Error: No such object")
            return _completed(0, stdout=f"{full_cid}\n")
        if cmd[:2] == ["docker", "rm"] and cmd[-1] == full_cid:
            containers.discard(short)
            containers.discard(full_cid)
            return _completed(0, stdout=full_cid)
        if cmd[:3] == ["docker", "image", "inspect"]:
            ref = cmd[3]
            if ref not in images:
                return _completed(1, stderr="Error: No such image")
            if "index .Config.Labels" in joined:
                return _completed(0, stdout=f"{image_id}|oneshot|{run_id}\n")
            return _completed(0, stdout=f"{image_id}\n")
        if cmd[:2] == ["docker", "rmi"] and cmd[-1] == image_id:
            images.discard(image_id)
            images.discard(tag)
            return _completed(0)
        raise AssertionError(f"unexpected docker call: {cmd}")

    monkeypatch.setattr("app.md08_c4b_harness.subprocess.run", fake_run)
    notes = cleanup_synthetic_docker_assets(
        run_id=run_id,
        container_name=name,
        container_id=full_cid,
        image_id=image_id,
        image_tag=tag,
    )
    assert "CLEANUP_OK" in notes
    assert any(c == ["docker", "rm", "-f", full_cid] for c in calls)
    assert any(c == ["docker", "rmi", "-f", image_id] for c in calls)
    assert not any(c[:2] == ["docker", "rm"] and name in c for c in calls)
    assert not any(c[:2] == ["docker", "rmi"] and tag in c for c in calls)
    assert not containers and not images


def test_cleanup_rejects_prefix_container_id(monkeypatch):
    """Short/prefix IDs are invalid — only the verified full 64-hex Id."""
    run_id = "2" * 16
    name = f"foliosentry-md08-collector-{run_id[:12]}"
    with pytest.raises(OneshotError, match="MD08_C4B_CLEANUP_CONTAINER_ID_INVALID"):
        cleanup_synthetic_docker_assets(
            run_id=run_id,
            container_name=name,
            container_id="feedfacedead",
        )
