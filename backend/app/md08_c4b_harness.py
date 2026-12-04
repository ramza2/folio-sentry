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
import re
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
    LABEL_PROJECT,
    LABEL_RUN_ID,
    MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5,
    MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED,
    POLICY_VERSION,
    MountPlan,
    OneshotError,
    assert_launch_identity,
    assert_linked_snapshot_allows_worker,
    build_oneshot_launch_plan,
    docker_ps_label_filter_argv,
    docker_run_argv,
    docker_stop_rm_argv,
    entrypoint_argv,
    hold_common_launcher_flock,
    load_and_bind_linked_snapshot_for_worker,
    load_backup_fixture,
    revalidate_pre_launch,
    snapshot_digest,
    validate_image_digest,
    validate_mount_plan,
)
from app.md08_collector_runtime import (
    ENV_ALLOW_NEW_TOKEN,
    ENV_ENABLED,
    ENV_SYNTHETIC_INTEGRATION,
    ENV_SYNTHETIC_SQLITE,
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
    # Import registers PriceBar on AuthBase.metadata for collect inserts.
    import app.price_models  # noqa: F401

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


def seed_progress_synthetic_sqlite(progress_dir: Path) -> Path:
    """Create pilot SQLite on the RW progress mount (Docker + in-process)."""
    import app.price_models  # noqa: F401

    if not progress_dir.is_dir():
        raise OneshotError("MD08_C4B_PROGRESS_MISSING")
    path = progress_dir / "synthetic.sqlite"
    engine = create_engine(f"sqlite:///{path}")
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
    os.chmod(path, 0o600)
    return path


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
    sqlite_path: str = ""
    exit_code: int | None = None
    container_id: str = ""
    stdout_tail: str = ""


def build_synthetic_docker_procedure(
    *,
    mounts: MountPlan,
    fixture: Path,
    now: datetime,
    image_id: str = IMAGE,
    evidence_dir: Path,
) -> SyntheticDockerProcedure:
    """Prepare real docker argv + identity + cleanup for synthetic Docker.

    Seeds scratch SQLite on the progress mount. Does not execute Docker unless
    ``execute_synthetic_docker_collect`` is called. Ops launcher remains blocked.
    """
    validated = validate_mount_plan(mounts)
    sqlite = seed_progress_synthetic_sqlite(validated.host_md08_progress)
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
    assert any(
        i > 0
        and argv[i - 1] == "-e"
        and a.startswith("FOLIOSENTRY_MD08_C3_SYNTHETIC_SQLITE_PATH=")
        for i, a in enumerate(argv)
    )
    assert any(
        i > 0
        and argv[i - 1] == "-e"
        and a.startswith("FOLIOSENTRY_MD08_C3_SYNTHETIC_WALL_CLOCK=")
        for i, a in enumerate(argv)
    )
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
        "sqlite_path": str(sqlite),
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
        sqlite_path=str(sqlite),
    )


def build_labeled_collector_image(
    *,
    backend_dir: Path,
    run_id: str,
    tag: str | None = None,
) -> tuple[str, str]:
    """Build Dockerfile.md08c4b with unique labels; return (image_id, tag)."""
    if not RUN_ID_SAFE(run_id):
        raise OneshotError("MD08_C4B_RUN_ID_INVALID")
    dockerfile = backend_dir / "Dockerfile.md08c4b"
    if not dockerfile.is_file():
        raise OneshotError("MD08_C4B_DOCKERFILE_MISSING")
    image_tag = tag or f"foliosentry-md08c4b-synth:local-{run_id[:12]}"
    cmd = [
        "docker", "build",
        "-f", str(dockerfile),
        "-t", image_tag,
        "--label", f"{LABEL_PROJECT}=oneshot",
        "--label", f"{LABEL_RUN_ID}={run_id}",
        "--label", f"foliosentry.md08c4b.policy={POLICY_VERSION}",
        str(backend_dir),
    ]
    built = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if built.returncode != 0:
        raise OneshotError("MD08_C4B_IMAGE_BUILD_FAILED")
    inspect = subprocess.run(
        ["docker", "image", "inspect", image_tag, "--format", "{{.Id}}"],
        check=False, capture_output=True, text=True,
    )
    if inspect.returncode != 0 or not inspect.stdout.strip().startswith("sha256:"):
        raise OneshotError("MD08_C4B_IMAGE_INSPECT_FAILED")
    image_id = inspect.stdout.strip()
    validate_image_digest(image_id)
    return image_id, image_tag


# Real Docker formats (distinct):
#   container .Id  -> 64 lowercase hex, NO "sha256:" prefix
#   image .Id / container .Image -> "sha256:" + 64 lowercase hex
_CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def RUN_ID_SAFE(run_id: str) -> bool:
    from app.md08_c4b_oneshot import RUN_ID_RE
    return RUN_ID_RE.fullmatch(run_id) is not None


def _validate_container_id(value: str) -> str:
    cid = value.strip()
    if _CONTAINER_ID_RE.fullmatch(cid) is None:
        raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_ID_INVALID")
    return cid


def _validate_image_id(value: str) -> str:
    iid = value.strip()
    if _IMAGE_ID_RE.fullmatch(iid) is None:
        raise OneshotError("MD08_C4B_CLEANUP_IMAGE_ID_INVALID")
    return iid


def _docker_not_found(proc: subprocess.CompletedProcess[str]) -> bool:
    # Docker CLI varies: "No such object" / "error: no such object:" / "No such image".
    blob = f"{proc.stdout or ''}{proc.stderr or ''}".lower()
    return "no such" in blob


def _inspect_container_identity(ref: str) -> tuple[str, str, str, str, str]:
    """Return (full_id, name, project_label, run_id_label, image_id) or raise.

    full_id is Docker container .Id (64-hex). image_id is .Image (sha256:…).
    """
    proc = subprocess.run(
        [
            "docker", "inspect", ref, "--format",
            "{{.Id}}|{{.Name}}|{{.Image}}|"
            f"{{{{index .Config.Labels \"{LABEL_PROJECT}\"}}}}|"
            f"{{{{index .Config.Labels \"{LABEL_RUN_ID}\"}}}}",
        ],
        check=False, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        if _docker_not_found(proc):
            raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_ABSENT")
        raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_INSPECT_FAILED")
    parts = (proc.stdout or "").strip().split("|")
    if len(parts) != 5:
        raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_INSPECT_FAILED")
    full_id, name, image_ref, project, rid = parts
    try:
        full_id = _validate_container_id(full_id)
        image_ref = _validate_image_id(image_ref)
    except OneshotError as exc:
        raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_INSPECT_FAILED") from exc
    return full_id, name.lstrip("/"), project, rid, image_ref


def _inspect_image_identity(ref: str) -> tuple[str, str, str]:
    """Return (full_id, project_label, run_id_label) or raise.

    full_id is Docker image .Id (sha256: + 64-hex), never a bare container Id.
    """
    proc = subprocess.run(
        [
            "docker", "image", "inspect", ref, "--format",
            "{{.Id}}|"
            f"{{{{index .Config.Labels \"{LABEL_PROJECT}\"}}}}|"
            f"{{{{index .Config.Labels \"{LABEL_RUN_ID}\"}}}}",
        ],
        check=False, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        if _docker_not_found(proc):
            raise OneshotError("MD08_C4B_CLEANUP_IMAGE_ABSENT")
        raise OneshotError("MD08_C4B_CLEANUP_IMAGE_INSPECT_FAILED")
    parts = (proc.stdout or "").strip().split("|")
    if len(parts) != 3:
        raise OneshotError("MD08_C4B_CLEANUP_IMAGE_INSPECT_FAILED")
    try:
        full_id = _validate_image_id(parts[0])
    except OneshotError as exc:
        raise OneshotError("MD08_C4B_CLEANUP_IMAGE_INSPECT_FAILED") from exc
    return full_id, parts[1], parts[2]


def _assert_cleanup_labels(*, project: str, labeled_run_id: str, run_id: str) -> None:
    if project != "oneshot" or labeled_run_id != run_id:
        raise OneshotError("MD08_C4B_CLEANUP_LABEL_MISMATCH")


def _assert_container_gone(full_id: str) -> None:
    proc = subprocess.run(
        ["docker", "inspect", full_id, "--format", "{{.Id}}"],
        check=False, capture_output=True, text=True,
    )
    if proc.returncode == 0:
        raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_RESIDUAL")
    if not _docker_not_found(proc):
        raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_VERIFY_FAILED")


def _assert_image_gone(ref: str) -> None:
    proc = subprocess.run(
        ["docker", "image", "inspect", ref, "--format", "{{.Id}}"],
        check=False, capture_output=True, text=True,
    )
    if proc.returncode == 0:
        raise OneshotError("MD08_C4B_CLEANUP_IMAGE_RESIDUAL")
    if not _docker_not_found(proc):
        raise OneshotError("MD08_C4B_CLEANUP_IMAGE_VERIFY_FAILED")


def cleanup_synthetic_docker_assets(
    *,
    run_id: str,
    container_name: str,
    container_id: str | None = None,
    image_id: str | None = None,
    image_tag: str | None = None,
) -> list[str]:
    """Remove only assets whose ID/name/run_id/labels all match this run.

    Never deletes by container name alone. Identity mismatch or inspect
    failure refuses deletion and raises OneshotError (explicit FAIL).
    """
    if not RUN_ID_SAFE(run_id):
        raise OneshotError("MD08_C4B_CLEANUP_RUN_ID_INVALID")
    if not container_name or not isinstance(container_name, str):
        raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_NAME_INVALID")

    expected_container_id: str | None = None
    if container_id:
        expected_container_id = _validate_container_id(container_id)
    expected_image_id: str | None = None
    if image_id:
        expected_image_id = _validate_image_id(image_id)

    notes: list[str] = []
    listed = subprocess.run(
        docker_ps_label_filter_argv(run_id=run_id) + ["--format", "{{.ID}}"],
        check=False, capture_output=True, text=True,
    )
    if listed.returncode != 0:
        raise OneshotError("MD08_C4B_CLEANUP_PS_FAILED")

    short_ids = [
        line.strip() for line in (listed.stdout or "").splitlines() if line.strip()
    ]
    verified_containers: list[str] = []
    for short_id in short_ids:
        try:
            full_id, name, project, labeled_rid, bound_image = (
                _inspect_container_identity(short_id)
            )
        except OneshotError as exc:
            if str(exc) == "MD08_C4B_CLEANUP_CONTAINER_ABSENT":
                notes.append(f"CONTAINER_ALREADY_ABSENT={short_id}")
                continue
            raise
        _assert_cleanup_labels(
            project=project, labeled_run_id=labeled_rid, run_id=run_id,
        )
        if name != container_name:
            raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_NAME_MISMATCH")
        if expected_container_id is not None and expected_container_id != full_id:
            raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_ID_MISMATCH")
        if expected_image_id is not None and expected_image_id != bound_image:
            raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_IMAGE_MISMATCH")
        verified_containers.append(full_id)

    if expected_container_id is not None and not verified_containers:
        # Expected full ID given but label filter found nothing: refuse
        # name-based deletion; only accept absence or exact labeled match.
        try:
            full_id, name, project, labeled_rid, bound_image = (
                _inspect_container_identity(expected_container_id)
            )
        except OneshotError as exc:
            if str(exc) == "MD08_C4B_CLEANUP_CONTAINER_ABSENT":
                notes.append(f"CONTAINER_ALREADY_ABSENT={expected_container_id}")
            else:
                raise
        else:
            _assert_cleanup_labels(
                project=project, labeled_run_id=labeled_rid, run_id=run_id,
            )
            if name != container_name:
                raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_NAME_MISMATCH")
            if expected_container_id != full_id:
                raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_ID_MISMATCH")
            if expected_image_id is not None and expected_image_id != bound_image:
                raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_IMAGE_MISMATCH")
            verified_containers.append(full_id)

    for full_id in verified_containers:
        removed = subprocess.run(
            ["docker", "rm", "-f", full_id],
            check=False, capture_output=True, text=True,
        )
        if removed.returncode != 0 and not _docker_not_found(removed):
            raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_RM_FAILED")
        _assert_container_gone(full_id)
        notes.append(f"RM_CONTAINER={full_id}")

    # Image: require inspectable sha256: ID + exact oneshot/run_id labels before rmi.
    # Never rmi a tag without confirming it resolves to the expected labeled ID.
    image_ref_for_delete: str | None = None
    if image_tag or expected_image_id:
        resolved_id: str | None = None
        if image_tag:
            try:
                tag_id, project, labeled_rid = _inspect_image_identity(image_tag)
            except OneshotError as exc:
                if str(exc) == "MD08_C4B_CLEANUP_IMAGE_ABSENT":
                    notes.append(f"IMAGE_TAG_ABSENT={image_tag}")
                    tag_id = None
                else:
                    raise
            if tag_id is not None:
                _assert_cleanup_labels(
                    project=project, labeled_run_id=labeled_rid, run_id=run_id,
                )
                if expected_image_id is not None and expected_image_id != tag_id:
                    raise OneshotError("MD08_C4B_CLEANUP_IMAGE_ID_MISMATCH")
                resolved_id = tag_id
        if expected_image_id is not None and resolved_id is None:
            try:
                id_only, project, labeled_rid = _inspect_image_identity(
                    expected_image_id,
                )
            except OneshotError as exc:
                if str(exc) == "MD08_C4B_CLEANUP_IMAGE_ABSENT":
                    notes.append(f"IMAGE_ID_ABSENT={expected_image_id}")
                    id_only = None
                else:
                    raise
            if id_only is not None:
                _assert_cleanup_labels(
                    project=project, labeled_run_id=labeled_rid, run_id=run_id,
                )
                if expected_image_id != id_only:
                    raise OneshotError("MD08_C4B_CLEANUP_IMAGE_ID_MISMATCH")
                resolved_id = id_only
        elif expected_image_id is not None and resolved_id is not None:
            if expected_image_id != resolved_id:
                raise OneshotError("MD08_C4B_CLEANUP_IMAGE_ID_MISMATCH")
        image_ref_for_delete = resolved_id

    if image_ref_for_delete:
        rmi = subprocess.run(
            ["docker", "rmi", "-f", image_ref_for_delete],
            check=False, capture_output=True, text=True,
        )
        if rmi.returncode != 0 and not _docker_not_found(rmi):
            raise OneshotError("MD08_C4B_CLEANUP_IMAGE_RMI_FAILED")
        _assert_image_gone(image_ref_for_delete)
        if image_tag:
            tag_check = subprocess.run(
                ["docker", "image", "inspect", image_tag, "--format", "{{.Id}}"],
                check=False, capture_output=True, text=True,
            )
            if tag_check.returncode == 0:
                raise OneshotError("MD08_C4B_CLEANUP_IMAGE_RESIDUAL")
            if not _docker_not_found(tag_check):
                raise OneshotError("MD08_C4B_CLEANUP_IMAGE_VERIFY_FAILED")
        notes.append(f"RMI_ID={image_ref_for_delete}")

    notes.append("CLEANUP_OK")
    return notes


def execute_cleanup_identity_smoke(
    *,
    parent: Path | None = None,
    evidence_out: Path | None = None,
) -> dict[str, object]:
    """Create unique labeled network=none assets and prove cleanup leaves none.

    Does not run collect-window. Uses a minimal alpine image with oneshot
    labels only — never touches ops mounts/DB/services.
    """
    if not docker_daemon_available():
        raise OneshotError("MD08_C4B_DOCKER_DAEMON_UNAVAILABLE")
    from app.md08_c4b_oneshot import COLLECTOR_CONTAINER_NAME, new_run_id

    run_id = new_run_id()
    container_name = f"{COLLECTOR_CONTAINER_NAME}-{run_id[:12]}"
    image_tag = f"foliosentry-md08c4b-cleanup-smoke:local-{run_id[:12]}"
    root = Path(tempfile.mkdtemp(prefix="md08c4b-cleanup-smoke-", dir=parent))
    try:
        os.chmod(root, 0o700)
        df = root / "Dockerfile"
        df.write_text("FROM alpine:3.20\nCMD [\"true\"]\n", encoding="utf-8")
        built = subprocess.run(
            [
                "docker", "build",
                "-f", str(df),
                "-t", image_tag,
                "--label", f"{LABEL_PROJECT}=oneshot",
                "--label", f"{LABEL_RUN_ID}={run_id}",
                "--label", f"foliosentry.md08c4b.policy={POLICY_VERSION}",
                str(root),
            ],
            check=False, capture_output=True, text=True,
        )
        if built.returncode != 0:
            raise OneshotError("MD08_C4B_IMAGE_BUILD_FAILED")
        image_id, project, labeled_rid = _inspect_image_identity(image_tag)
        _assert_cleanup_labels(
            project=project, labeled_run_id=labeled_rid, run_id=run_id,
        )
        created = subprocess.run(
            [
                "docker", "create",
                "--name", container_name,
                "--network", "none",
                "--label", f"{LABEL_PROJECT}=oneshot",
                "--label", f"{LABEL_RUN_ID}={run_id}",
                image_tag,
                "true",
            ],
            check=False, capture_output=True, text=True,
        )
        if created.returncode != 0:
            raise OneshotError("MD08_C4B_CLEANUP_SMOKE_CREATE_FAILED")
        container_id = _validate_container_id((created.stdout or "").strip())
        full_id, name, project, labeled_rid, bound_image = (
            _inspect_container_identity(container_id)
        )
        if full_id != container_id or name != container_name:
            raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_ID_MISMATCH")
        _assert_cleanup_labels(
            project=project, labeled_run_id=labeled_rid, run_id=run_id,
        )
        if bound_image != image_id:
            raise OneshotError("MD08_C4B_CLEANUP_CONTAINER_IMAGE_MISMATCH")

        cleanup_notes = cleanup_synthetic_docker_assets(
            run_id=run_id,
            container_name=container_name,
            container_id=container_id,
            image_id=image_id,
            image_tag=image_tag,
        )

        residual_c = subprocess.run(
            docker_ps_label_filter_argv(run_id=run_id) + ["-q"],
            check=False, capture_output=True, text=True,
        )
        residual_i = subprocess.run(
            [
                "docker", "images", "-q",
                "--filter", f"label={LABEL_PROJECT}=oneshot",
                "--filter", f"label={LABEL_RUN_ID}={run_id}",
            ],
            check=False, capture_output=True, text=True,
        )
        leftover_c = [x for x in (residual_c.stdout or "").splitlines() if x.strip()]
        leftover_i = [x for x in (residual_i.stdout or "").splitlines() if x.strip()]
        if leftover_c or leftover_i:
            raise OneshotError("MD08_C4B_CLEANUP_SMOKE_RESIDUAL")

        payload: dict[str, object] = {
            "schema": "MD08C4B_CLEANUP_IDENTITY_SMOKE_V1",
            "run_id": run_id,
            "container_name": container_name,
            "container_id": container_id,
            "image_id": image_id,
            "image_tag": image_tag,
            "network_mode": "none",
            "cleanup": cleanup_notes,
            "residual_containers": leftover_c,
            "residual_images": leftover_i,
            "passed": True,
        }
        if evidence_out is not None:
            evidence_out.parent.mkdir(parents=True, exist_ok=True)
            evidence_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.chmod(evidence_out, 0o600)
            payload["evidence_path"] = str(evidence_out)
        return payload
    except Exception:
        cleanup_synthetic_docker_assets(
            run_id=run_id,
            container_name=container_name,
            image_tag=image_tag,
        )
        raise
    finally:
        shutil.rmtree(root, ignore_errors=True)


def execute_synthetic_docker_collect(
    *,
    backend_dir: Path,
    parent: Path | None = None,
    now: datetime = QUIET,
    hard_timeout_seconds: float = 30.0,
    evidence_out: Path | None = None,
) -> SyntheticDockerProcedure:
    """Build unique image + run one network=none synthetic collect-window.

    Uses scratch paths only. Does not touch ops mounts/DB/services.
    Ops launcher constant remains blocked — this harness bypasses the ops
    script for MiniPC synthetic verification only.
    """
    if not docker_daemon_available():
        raise OneshotError("MD08_C4B_DOCKER_DAEMON_UNAVAILABLE")
    root, mounts, fixture = prepare_scratch_workspace(parent, now=now)
    evidence_dir = _private_dir(root / "evidence")
    provisional = build_oneshot_launch_plan(
        image_digest=IMAGE,
        approval_id=APPROVAL_ID,
        mounts=validate_mount_plan(mounts),
        hard_timeout_seconds=hard_timeout_seconds,
        uid=1000,
        gid=1000,
        network_mode="none",
    )
    run_id = provisional.run_id
    image_id = ""
    image_tag = ""
    try:
        image_id, image_tag = build_labeled_collector_image(
            backend_dir=backend_dir, run_id=run_id,
        )
        procedure = build_synthetic_docker_procedure(
            mounts=mounts,
            fixture=fixture,
            now=now,
            image_id=image_id,
            evidence_dir=evidence_dir,
        )
        validated = validate_mount_plan(mounts)
        if not Path(procedure.sqlite_path).is_file():
            seed_progress_synthetic_sqlite(validated.host_md08_progress)
        backup = load_backup_fixture(fixture, now=now)
        plan = build_oneshot_launch_plan(
            image_digest=image_id,
            approval_id=APPROVAL_ID,
            mounts=validated,
            hard_timeout_seconds=hard_timeout_seconds,
            uid=1000,
            gid=1000,
            network_mode="none",
            run_id=run_id,
        )
        assert_launch_identity(plan)
        snap = revalidate_pre_launch(
            mounts=validated,
            now=now,
            backup=backup,
            run_budget_seconds=plan.run_budget_seconds,
        )
        digest = snapshot_digest(snap)
        if digest != procedure.snapshot_digest:
            raise OneshotError("MD08_C4B_SNAPSHOT_DIGEST_MISMATCH")
        argv = docker_run_argv(
            plan,
            linked_snapshot_digest=digest,
            allow_synthetic_harness=True,
            synthetic_wall_clock=now.isoformat(),
        )
        # Keep container for ID/logs evidence; cleanup_synthetic removes it.
        run_argv = [a for a in argv if a != "--rm"]
        host_timeout = int(hard_timeout_seconds) + 60
        started = subprocess.run(
            run_argv, check=False, capture_output=True, text=True,
            timeout=host_timeout,
        )
        exit_code = int(started.returncode)
        stdout = (started.stdout or "") + (started.stderr or "")
        inspect = subprocess.run(
            ["docker", "inspect", plan.container_name, "--format", "{{.Id}}"],
            check=False, capture_output=True, text=True,
        )
        container_id = (inspect.stdout or "").strip()
        if not container_id:
            # Fallback: label filter.
            listed = subprocess.run(
                docker_ps_label_filter_argv(run_id=run_id) + ["-q"],
                check=False, capture_output=True, text=True,
            )
            container_id = (listed.stdout or "").strip().splitlines()[0] if listed.stdout else ""
        if container_id:
            logs = subprocess.run(
                ["docker", "logs", container_id],
                check=False, capture_output=True, text=True,
            )
            stdout = (logs.stdout or "") + (logs.stderr or "") + "\n" + stdout
        cleanup_notes = cleanup_synthetic_docker_assets(
            run_id=run_id,
            container_name=plan.container_name,
            container_id=container_id or None,
            image_id=image_id,
            image_tag=image_tag,
        )
        payload = {
            "schema": "MD08C4B_DOCKER_HARNESS_EVIDENCE_V1",
            "policy": HARNESS_POLICY,
            "run_id": run_id,
            "container_name": plan.container_name,
            "container_id": container_id,
            "image_id": image_id,
            "image_tag": image_tag,
            "snapshot_digest": digest,
            "sqlite_path": procedure.sqlite_path,
            "network_mode": "none",
            "ops_launcher_blocked": True,
            "ops_activation_requires_c5": True,
            "docker_executed": True,
            "exit_code": exit_code,
            "cleanup": cleanup_notes,
            "stdout_tail": "\n".join(stdout.splitlines()[-80:]),
        }
        procedure.evidence_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.chmod(procedure.evidence_path, 0o600)
        final_evidence = procedure.evidence_path
        if evidence_out is not None:
            evidence_out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(procedure.evidence_path, evidence_out)
            os.chmod(evidence_out, 0o600)
            final_evidence = evidence_out
        return SyntheticDockerProcedure(
            image_id=image_id,
            argv=tuple(argv),
            stop_rm=tuple(tuple(cmd) for cmd in docker_stop_rm_argv(plan)),
            snapshot_digest=digest,
            run_id=run_id,
            container_name=plan.container_name,
            evidence_path=final_evidence,
            fault_matrix=procedure.fault_matrix,
            docker_available=True,
            executed=True,
            sqlite_path=procedure.sqlite_path,
            exit_code=exit_code,
            container_id=container_id,
            stdout_tail=payload["stdout_tail"],
        )
    except Exception:
        if run_id:
            cleanup_synthetic_docker_assets(
                run_id=run_id,
                container_name=provisional.container_name,
                image_id=image_id or None,
                image_tag=image_tag or None,
            )
        raise
    finally:
        if "/.local/state/folio-sentry/" not in str(root) and "/.config/folio-sentry/" not in str(root):
            shutil.rmtree(root, ignore_errors=True)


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
    "build_labeled_collector_image",
    "build_synthetic_docker_procedure",
    "cleanup_synthetic_docker_assets",
    "cloud_na_case_ids",
    "cloud_pass_case_ids",
    "cloud_unit_pass_case_ids",
    "docker_daemon_available",
    "execute_cleanup_identity_smoke",
    "execute_synthetic_docker_collect",
    "harness_matrix",
    "mini_pc_procedure_lines",
    "prepare_scratch_workspace",
    "run_inprocess_synthetic_worker",
    "run_network_none_harness",
    "seed_progress_synthetic_sqlite",
    "temporary_env",
    "write_quiet_backup_fixture",
)
