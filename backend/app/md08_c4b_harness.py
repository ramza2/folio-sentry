"""MD08C4-B: network=none synthetic harness (Cloud unit + C4-C Docker-ready).

Cloud: in-process synthetic plan/start/worker with temp SQLite + fixtures.
Docker/cgroup cases remain N/A until MiniPC C4-C — unit PASS ≠ containment PASS.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import json
import os
import secrets
import shutil
import subprocess
import tempfile
from typing import Iterator, Literal, Mapping

from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.auth_models import AuthBase
from app.kis_readonly import TOKEN_PATH, KisCredentials
from app.md08_c4b_oneshot import (
    MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5,
    MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED,
    POLICY_VERSION,
    MountPlan,
    OneshotError,
    assert_launch_identity,
    assert_linked_snapshot_allows_worker,
    build_oneshot_launch_plan,
    docker_run_argv,
    docker_stop_rm_argv,
    entrypoint_argv,
    hold_common_launcher_flock,
    load_and_bind_linked_snapshot_for_worker,
    load_backup_fixture,
    revalidate_pre_launch,
    snapshot_digest,
    validate_mount_plan,
)
from app.md08_collector_runtime import (
    ENV_ALLOW_NEW_TOKEN,
    ENV_ENABLED,
    ENV_SYNTHETIC_INTEGRATION,
    ENV_SYNTHETIC_WALL_CLOCK,
    PILOT_SCOPE,
    adopt_sealed_permit_in_process,
    build_ops_bundle,
    build_pilot_approval,
    collect_one_window_ops,
    create_pilot_job,
    seal_supervisor_channel,
)
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
from app.md08_long_history_collector import CollectorError
from app.md08_long_history_planner import Md06ScheduleInput
from app.md08_md06_ops_refresh import refresh_projection_and_observation
from app.md08_path_contracts import container_layout
from app.md08_process_isolation import (
    C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD,
    PDEATHSIG_SETUP_FAILED_EXIT,
)
from app.md08_progress_store import instrument_key
from app.portfolio_models import Instrument, TrackedInstrument

HARNESS_POLICY = "MD08C4B_HARNESS_T1_T14_V3"
HarnessVerdict = Literal["PASS_UNIT", "FAIL", "N_A_DOCKER_C4C"]
QUIET = datetime(2026, 12, 6, 3, 0, tzinfo=timezone.utc)  # Sun 12:00 KST
MD06_OPEN = datetime(2026, 12, 1, 8, 0, tzinfo=ZoneInfo("Asia/Seoul"))
APPROVAL_ID = "PILOT_1Y_005930_AAPL"
IMAGE = "sha256:" + ("c" * 64)
KR_KEY = instrument_key("KR", "005930")
CREDS = KisCredentials("synthetic-appkey", "synthetic-appsecret")


@contextmanager
def temporary_env(updates: Mapping[str, str | None]) -> Iterator[None]:
    """Set/clear env keys without pytest monkeypatch; restore on exit."""
    prior: dict[str, str | None] = {}
    try:
        for key, value in updates.items():
            prior[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, old in prior.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def docker_daemon_available() -> bool:
    try:
        completed = subprocess.run(
            ["docker", "info"],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


@dataclass(frozen=True, slots=True)
class HarnessCase:
    case_id: str
    title: str
    cloud_verdict: HarnessVerdict
    notes: str


# T1–T14: Docker/cgroup = N/A; unit-covered ≠ containment PASS.
HARNESS_CASES: tuple[HarnessCase, ...] = (
    HarnessCase("T1", "Parent-death in-ns", "N_A_DOCKER_C4C",
                "Requires dedicated container cgroup; not claimed by unit PASS"),
    HarnessCase("T2", "docker stop mid-worker", "N_A_DOCKER_C4C",
                "Requires Docker daemon; unit PASS is not containment PASS"),
    HarnessCase("T3", "Host CLI kill / client SIGHUP", "N_A_DOCKER_C4C",
                "Requires real docker run client lifecycle on MiniPC"),
    HarnessCase("T4", "Inner hard timeout TERM→KILL", "PASS_UNIT",
                "C3 process isolation unit tests; not Docker containment"),
    HarnessCase("T5", "Nested descendant group kill", "PASS_UNIT",
                "C3 descendant unit tests; not Docker containment"),
    HarnessCase("T6", "Cgroup empty after stop", "N_A_DOCKER_C4C",
                f"C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD={C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD}"),
    HarnessCase("T7", "Shared md06-collector.lock fail-closed", "PASS_UNIT",
                "Execution-safety flock unit + C4-B path contracts"),
    HarnessCase("T8", "MD08 progress flock reclaim", "PASS_UNIT",
                "Progress store recovery unit tests"),
    HarnessCase("T9", "HTTP intent durability after kill", "PASS_UNIT",
                "C1/C2 intent/recover unit contracts"),
    HarnessCase("T10", "Timeout ≠ coverage; intent preserved", "PASS_UNIT",
                "C2/C3 timeout vs intent unit coverage"),
    HarnessCase("T11", "Restart forbidden (oneshot recreate)", "PASS_UNIT",
                "Launch plan restart=no; compose restart: \"no\""),
    HarnessCase("T12", "Path contract negative refuse start", "PASS_UNIT",
                "validate_mount_plan / linked refresh path-before-mutate"),
    HarnessCase("T13", "network=none egress + LIVE_HTTPS blocked", "PASS_UNIT",
                "Plan network_mode=none; LIVE_HTTPS=False; argv no sock"),
    HarnessCase("T14", "PDEATHSIG setup fail-closed", "PASS_UNIT",
                f"Exit {PDEATHSIG_SETUP_FAILED_EXIT} (C3 unit)"),
)


@dataclass(slots=True)
class HarnessEvidence:
    root: Path
    run_id: str
    snapshot_digest: str
    outcomes: list[str] = field(default_factory=list)
    cleaned: bool = False


def harness_matrix() -> Mapping[str, HarnessCase]:
    return {case.case_id: case for case in HARNESS_CASES}


def cloud_unit_pass_case_ids() -> tuple[str, ...]:
    return tuple(c.case_id for c in HARNESS_CASES if c.cloud_verdict == "PASS_UNIT")


def cloud_na_case_ids() -> tuple[str, ...]:
    return tuple(c.case_id for c in HARNESS_CASES if c.cloud_verdict == "N_A_DOCKER_C4C")


def assert_harness_invariants() -> None:
    assert len(HARNESS_CASES) == 14
    assert MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is False
    assert MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED is True
    assert MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5 is True
    assert C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD is False
    ids = [c.case_id for c in HARNESS_CASES]
    assert ids == [f"T{i}" for i in range(1, 15)]
    assert set(cloud_na_case_ids()) == {"T1", "T2", "T3", "T6"}
    # Never promote unit PASS to containment PASS.
    for case in HARNESS_CASES:
        if case.cloud_verdict == "PASS_UNIT":
            assert "containment" not in case.notes.lower() or "not" in case.notes.lower()


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)


def write_quiet_backup_fixture(path: Path) -> Path:
    _write_json(
        path,
        {
            "schema": "MD08C4B_BACKUP_FIXTURE_V1",
            "timer_active": False,
            "service_active": False,
            "unit_file_state": "disabled",
            "next_fire_at": None,
            "clarity": "KNOWN",
            "imminent": False,
        },
    )
    return path


def _seed_source(source: Path, *, recorded_at: datetime) -> None:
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
                "counts": {"attempts": 1, "empty": 0, "inserted": 0, "unchanged": 1},
            },
        )


def _usec(dt: datetime | None) -> str:
    return "0" if dt is None else str(int(dt.timestamp() * 1_000_000))


def _fake_show(*, now: datetime, kr_next: datetime, us_next: datetime):
    return {
        "foliosentry-collect-kr.timer": {
            "Id": "foliosentry-collect-kr.timer",
            "ActiveState": "active", "SubState": "waiting",
            "UnitFileState": "enabled",
            "NextElapseUSecRealtime": _usec(kr_next),
            "NextElapseRealtime": "n/a",
        },
        "foliosentry-collect@KR.service": {
            "Id": "foliosentry-collect@KR.service",
            "ActiveState": "inactive", "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0", "NextElapseRealtime": "n/a",
        },
        "foliosentry-collect-us.timer": {
            "Id": "foliosentry-collect-us.timer",
            "ActiveState": "active", "SubState": "waiting",
            "UnitFileState": "enabled",
            "NextElapseUSecRealtime": _usec(us_next),
            "NextElapseRealtime": "n/a",
        },
        "foliosentry-collect@US.service": {
            "Id": "foliosentry-collect@US.service",
            "ActiveState": "inactive", "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0", "NextElapseRealtime": "n/a",
        },
        "foliosentry-backup.timer": {
            "Id": "foliosentry-backup.timer",
            "ActiveState": "inactive", "SubState": "dead",
            "UnitFileState": "disabled",
            "NextElapseUSecRealtime": _usec(now + timedelta(hours=12)),
            "NextElapseRealtime": "n/a",
        },
        "foliosentry-backup.service": {
            "Id": "foliosentry-backup.service",
            "ActiveState": "inactive", "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0", "NextElapseRealtime": "n/a",
        },
    }


def _valid_next_fires(after: datetime) -> tuple[datetime, datetime]:
    from app.md08_long_history_planner import md06_timer_fire_at
    from zoneinfo import ZoneInfo

    def nxt(market: str) -> datetime:
        zone = ZoneInfo("Asia/Seoul" if market == "KR" else "America/New_York")
        day = after.astimezone(zone).date()
        for _ in range(14):
            if day.weekday() in (1, 2, 3, 4, 5):
                candidate = md06_timer_fire_at(market, day)
                if candidate > after + timedelta(hours=3):
                    return candidate
            day = day + timedelta(days=1)
        raise RuntimeError("no fire")

    return nxt("KR"), nxt("US")


def _seed_pilot_db(tmp: Path):
    db = tmp / "harness.sqlite"
    engine = create_engine(f"sqlite:///{db}")
    AuthBase.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        kr = Instrument(
            id=uuid4(), market="KR", exchange_mic="XKRX", symbol="005930",
            normalized_symbol="005930", name="Samsung", currency="KRW",
            asset_type="STOCK", timezone="Asia/Seoul", active=True,
        )
        us = Instrument(
            id=uuid4(), market="US", exchange_mic="XNAS", symbol="AAPL",
            normalized_symbol="AAPL", name="Apple", currency="USD",
            asset_type="STOCK", timezone="America/New_York", active=True,
        )
        session.add_all([kr, us])
        session.add(TrackedInstrument(id=uuid4(), instrument_id=kr.id, kind="WATCH"))
        session.add(TrackedInstrument(id=uuid4(), instrument_id=us.id, kind="WATCH"))
        session.commit()
    finally:
        session.close()
    return Session


def _quiet_schedule():
    return (
        Md06ScheduleInput(
            market="KR", in_collection_window=False, timer_active=False,
            collector_lock_held=False, active_target_count=0,
            schedule_clarity="KNOWN", next_timer_fire_at=None,
        ),
        Md06ScheduleInput(
            market="US", in_collection_window=False, timer_active=False,
            collector_lock_held=False, active_target_count=0,
            schedule_clarity="KNOWN", next_timer_fire_at=None,
        ),
    )


class _StubTransport:
    md08c2_synthetic_transport = True
    md08c2_cancellable = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def cancel_in_flight(self) -> None:
        return None

    def __call__(self, method, path, headers, params=None, body=None):  # noqa: ANN001
        self.calls.append((method, path))
        if path == TOKEN_PATH:
            return {"access_token": "synthetic-token-123456", "expires_in": 86400}
        return {"rt_cd": "0", "output2": []}


def prepare_scratch_workspace(
    parent: Path | None = None,
    *,
    now: datetime = QUIET,
) -> tuple[Path, MountPlan, Path]:
    """Temp paths only — never production ~/.local/state or ~/.config."""
    root = Path(tempfile.mkdtemp(prefix="md08c4b-harness-", dir=parent))
    os.chmod(root, 0o700)
    source = _private_dir(root / "config")
    kis = _private_dir(root / "kis-shared")
    progress = _private_dir(root / "progress")
    projection = _private_dir(root / "state") / "md06-ro"
    appkey = root / "kis_appkey"
    appsecret = root / "kis_appsecret"
    fixture = root / "backup-fixture.json"
    appkey.write_bytes(b"synthetic-appkey")
    appsecret.write_bytes(b"synthetic-appsecret")
    os.chmod(appkey, 0o600)
    os.chmod(appsecret, 0o600)
    write_quiet_backup_fixture(fixture)
    _seed_source(source, recorded_at=now)
    kr_next, us_next = _valid_next_fires(now)
    table = _fake_show(now=now, kr_next=kr_next, us_next=us_next)

    def show(unit: str):
        return table[unit]

    refresh_projection_and_observation(
        source_config_dir=source,
        projection_dir=projection,
        kis_shared_dir=kis,
        lock_root=kis,
        show=show,
        now=now,
    )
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
    return root, mounts, fixture


def run_inprocess_synthetic_worker(
    *,
    mounts: MountPlan,
    now: datetime,
    inject_failure: Literal["", "window_open", "duplicate_flock"] = "",
    session_factory=None,
) -> list[str]:
    """Fixed-clock synthetic plan → start → worker (temp SQLite, no KIS).

    Does not require pytest monkeypatch — uses temporary_env.
    """
    outcomes: list[str] = []
    env_updates = {
        ENV_ENABLED: "yes",
        ENV_ALLOW_NEW_TOKEN: "yes",
        ENV_SYNTHETIC_INTEGRATION: "yes",
        ENV_SYNTHETIC_WALL_CLOCK: now.isoformat(),
    }
    with temporary_env(env_updates):
        if session_factory is None:
            db_root = _private_dir(
                mounts.host_md08_progress.parent
                / f"db-{os.getpid()}-{secrets.token_hex(4)}"
            )
            session_factory = _seed_pilot_db(db_root)
        approval = build_pilot_approval(APPROVAL_ID)
        assert approval.scope == PILOT_SCOPE
        if inject_failure == "duplicate_flock":
            with hold_common_launcher_flock(mounts.host_md08_progress):
                try:
                    with hold_common_launcher_flock(mounts.host_md08_progress):
                        outcomes.append("DUPLICATE_FLOCK_UNEXPECTED")
                except OneshotError as exc:
                    if "DUPLICATE_RUN_ACTIVE" in str(exc):
                        outcomes.append("DUPLICATE_FLOCK_BLOCKED")
                    else:
                        raise
            return outcomes
        clock = MD06_OPEN if inject_failure == "window_open" else now
        # Bind the same linked snapshot used by PID1 safety (no re-mix).
        bound = load_and_bind_linked_snapshot_for_worker(
            projection_dir=mounts.host_md06_ro,
            kis_shared_dir=mounts.host_kis_shared,
            now=now,
            run_budget_seconds=60.0,
        )
        outcomes.append(f"SNAPSHOT_BOUND={snapshot_digest(bound)[:12]}")
        bundle = build_ops_bundle(
            md06_dir=mounts.host_kis_shared,
            progress_dir=mounts.host_md08_progress,
            md06_schedule_dir=mounts.host_md06_ro,
            require_split_roots=True,
            session_factory=session_factory,
            approval=approval,
            outbound_https=False,
            allow_new_token=True,
            schedule_provider=lambda: _quiet_schedule(),
            clock=lambda: clock,
        )
        create_pilot_job(
            bundle.progress, approval=approval, target_end=date(2026, 12, 1),
        )
        with bundle.controller.execution_lock():
            bundle.controller.start_or_resume_wait()
        outcomes.append("PLAN_START_OK")
        channel = seal_supervisor_channel(approval=approval, allow_synthetic=True)
        permit = adopt_sealed_permit_in_process(channel, approval=approval)
        if inject_failure == "window_open":
            try:
                collect_one_window_ops(
                    bundle, KR_KEY, credentials=CREDS,
                    supervisor_permit=permit, transport=_StubTransport(),
                )
                outcomes.append("WINDOW_OPEN_UNEXPECTED")
            except CollectorError as exc:
                if "MD08_MD06_WINDOW_OPEN" in str(exc):
                    outcomes.append("WINDOW_OPEN_BLOCKED")
                else:
                    raise
            return outcomes
        result = collect_one_window_ops(
            bundle, KR_KEY, credentials=CREDS,
            supervisor_permit=permit, transport=_StubTransport(),
        )
        outcomes.append(f"WORKER_{result.outcome}")
        return outcomes


@dataclass(frozen=True, slots=True)
class SyntheticDockerProcedure:
    """Executable network=none Docker plan — Cloud may leave this unexecuted."""

    image_id: str
    argv: tuple[str, ...]
    stop_rm: tuple[tuple[str, ...], ...]
    snapshot_digest: str
    run_id: str
    container_name: str
    evidence_path: Path
    fault_matrix: tuple[str, ...]
    docker_available: bool
    executed: bool


def build_synthetic_docker_procedure(
    *,
    mounts: MountPlan,
    fixture: Path,
    now: datetime,
    image_id: str = IMAGE,
    evidence_dir: Path,
) -> SyntheticDockerProcedure:
    """Prepare real docker argv + identity + cleanup for C4-C synthetic only.

    Does not execute Docker. Cloud must report N/A when not run.
    Ops launcher remains blocked until separate C5 approval.
    """
    validated = validate_mount_plan(mounts)
    backup = load_backup_fixture(fixture, now=now)
    plan = build_oneshot_launch_plan(
        image_digest=image_id,
        approval_id=APPROVAL_ID,
        mounts=validated,
        hard_timeout_seconds=30.0,
        uid=1000,
        gid=1000,
        network_mode="none",
    )
    assert_launch_identity(plan)
    snap = revalidate_pre_launch(
        mounts=validated,
        now=now,
        backup=backup,
        run_budget_seconds=plan.run_budget_seconds,
    )
    digest = snapshot_digest(snap)
    # Same digest must survive into PID1 — no second snapshot mix.
    argv = docker_run_argv(
        plan,
        linked_snapshot_digest=digest,
        allow_synthetic_harness=True,
        synthetic_wall_clock=now.isoformat(),
    )
    assert "--allow-synthetic-harness" in argv
    assert entrypoint_argv(plan, allow_synthetic_harness=True) == argv[
        -len(entrypoint_argv(plan, allow_synthetic_harness=True)):
    ]
    stop_rm = tuple(tuple(cmd) for cmd in docker_stop_rm_argv(plan))
    evidence_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(evidence_dir, 0o700)
    evidence = evidence_dir / f"md08c4b-harness-{plan.run_id}.json"
    payload = {
        "schema": "MD08C4B_DOCKER_HARNESS_EVIDENCE_V1",
        "policy": HARNESS_POLICY,
        "run_id": plan.run_id,
        "container_name": plan.container_name,
        "image_id": image_id,
        "snapshot_digest": digest,
        "network_mode": plan.network_mode,
        "ops_launcher_blocked": True,
        "ops_activation_requires_c5": True,
        "fault_cases": [c.case_id for c in HARNESS_CASES],
        "docker_executed": False,
    }
    evidence.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(evidence, 0o600)
    return SyntheticDockerProcedure(
        image_id=image_id,
        argv=tuple(argv),
        stop_rm=stop_rm,
        snapshot_digest=digest,
        run_id=plan.run_id,
        container_name=plan.container_name,
        evidence_path=evidence,
        fault_matrix=tuple(c.case_id for c in HARNESS_CASES),
        docker_available=docker_daemon_available(),
        executed=False,
    )


def run_network_none_harness(
    *,
    parent: Path | None = None,
    now: datetime = QUIET,
) -> HarnessEvidence:
    """Full Cloud harness without pytest monkeypatch."""
    root, mounts, fixture = prepare_scratch_workspace(parent, now=now)
    evidence = HarnessEvidence(root=root, run_id="", snapshot_digest="")
    try:
        for path in (
            mounts.host_kis_shared, mounts.host_md06_ro, mounts.host_md08_progress,
        ):
            assert "/.local/state/folio-sentry/" not in str(path)
            assert "/.config/folio-sentry/" not in str(path)
        # Mount validate before flock create.
        validated = validate_mount_plan(mounts)
        backup = load_backup_fixture(fixture, now=now)
        with hold_common_launcher_flock(validated.host_md08_progress):
            plan = build_oneshot_launch_plan(
                image_digest=IMAGE,
                approval_id=APPROVAL_ID,
                mounts=validated,
                hard_timeout_seconds=30.0,
                uid=1000,
                gid=1000,
            )
            evidence.run_id = plan.run_id
            snap = revalidate_pre_launch(
                mounts=validated,
                now=now,
                backup=backup,
                run_budget_seconds=plan.run_budget_seconds,
            )
            evidence.snapshot_digest = snapshot_digest(snap)
            argv = docker_run_argv(
                plan,
                linked_snapshot_digest=evidence.snapshot_digest,
            )
            assert "python -m" not in " ".join(argv)
            evidence.outcomes.append("ARGV_OK")
        procedure = build_synthetic_docker_procedure(
            mounts=validated,
            fixture=fixture,
            now=now,
            evidence_dir=root / "evidence",
        )
        evidence.outcomes.append(
            "DOCKER_N_A_CLOUD"
            if not procedure.executed
            else "DOCKER_EXECUTED_UNEXPECTED"
        )
        if not procedure.docker_available:
            evidence.outcomes.append("DOCKER_DAEMON_ABSENT")
        session_factory = _seed_pilot_db(_private_dir(root / "pilot-db"))
        evidence.outcomes.extend(
            run_inprocess_synthetic_worker(
                mounts=validated, now=now, session_factory=session_factory,
            )
        )
        evidence.outcomes.extend(
            run_inprocess_synthetic_worker(
                mounts=validated, now=now,
                inject_failure="duplicate_flock",
                session_factory=session_factory,
            )
        )
        progress2 = _private_dir(root / "progress-window-open")
        mounts2 = MountPlan(
            host_kis_shared=validated.host_kis_shared,
            host_md06_ro=validated.host_md06_ro,
            host_md08_progress=progress2,
            host_kis_appkey=validated.host_kis_appkey,
            host_kis_appsecret=validated.host_kis_appsecret,
            container_kis_state=validated.container_kis_state,
            container_md06_ro=validated.container_md06_ro,
            container_md08_progress=validated.container_md08_progress,
            container_kis_appkey=validated.container_kis_appkey,
            container_kis_appsecret=validated.container_kis_appsecret,
        )
        evidence.outcomes.extend(
            run_inprocess_synthetic_worker(
                mounts=mounts2, now=now,
                inject_failure="window_open",
                session_factory=session_factory,
            )
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)
        evidence.cleaned = not root.exists()
    return evidence


def mini_pc_procedure_lines() -> tuple[str, ...]:
    return (
        "1. Build collector image offline; pin sha256 privately.",
        "2. Scratch dirs only (0700); never production mounts for lock tests.",
        "3. Publish RO projection + linked observation + explicit backup fixture.",
        "4. build_synthetic_docker_procedure → docker run --network=none (C4-C synthetic).",
        "5. Execute T1–T14; unit PASS ≠ containment PASS; require T1–T6 Docker proofs.",
        "6. Confirm container absent and no orphan PIDs before containment PASS.",
        "7. Keep MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED; ops launcher unlock = C5 only.",
        f"policy={HARNESS_POLICY} oneshot={POLICY_VERSION}",
    )


def cloud_pass_case_ids() -> tuple[str, ...]:
    return cloud_unit_pass_case_ids()


__all__ = (
    "HARNESS_CASES",
    "HARNESS_POLICY",
    "HarnessCase",
    "HarnessEvidence",
    "SyntheticDockerProcedure",
    "assert_harness_invariants",
    "build_synthetic_docker_procedure",
    "cloud_na_case_ids",
    "cloud_pass_case_ids",
    "cloud_unit_pass_case_ids",
    "docker_daemon_available",
    "harness_matrix",
    "mini_pc_procedure_lines",
    "prepare_scratch_workspace",
    "run_inprocess_synthetic_worker",
    "run_network_none_harness",
    "temporary_env",
    "write_quiet_backup_fixture",
)
