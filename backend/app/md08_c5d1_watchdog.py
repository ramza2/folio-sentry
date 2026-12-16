"""MD08C5-D1: bounded, local Docker supervisor for synthetic scratch only.

Real launcher and live HTTPS remain hard-blocked. Never run this with ops
mounts. Every mutation is restricted to the full ID returned by docker
create, with independently verified name/image/run/policy labels.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from typing import Callable

from app.md08_c4b_oneshot import (
    LABEL_POLICY, LABEL_PROJECT, LABEL_RUN_ID,
    MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED,
    OneshotError, build_oneshot_launch_plan, docker_run_argv,
    estimate_run_budget_seconds,
    hold_common_launcher_flock, load_and_bind_linked_snapshot_for_worker,
    snapshot_digest, validate_mount_plan, validate_image_digest,
)
from app.md08_c4b_harness import (
    APPROVAL_ID, QUIET, prepare_scratch_workspace, seed_progress_synthetic_sqlite,
    _fake_show, _valid_next_fires, _usec,
)
from app.md08_c5c2_host_admission import (
    CLEANUP_RESERVE_SECONDS, ENV_HOST_DEADLINE_MONOTONIC, validate_host_admission,
)
from app.md08_md06_ops_refresh import refresh_projection_and_observation
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
from app.md08_c5f2d2_relay_lifecycle import (
    ENV_SYNTHETIC_RELAY_PROBE, MOUNT_TARGET, PROBE_MARKER, RelayChildren, RelayError,
)

_CID = re.compile(r"^[0-9a-f]{64}$")
_REV = re.compile(r"^[0-9a-f]{40}$")
_RUN = re.compile(r"^[0-9a-f]{32}$")
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")


@dataclass(frozen=True, slots=True)
class WatchdogEvidence:
    scratch: str
    run_id: str
    image_id: str
    container_id: str | None
    exit_code: int | None
    cleanup_verified: bool
    synthetic_outcome_seen: bool
    elapsed_seconds: float
    reason: str


def _local_run(args, timeout):
    # Do not inherit DOCKER_HOST/CONTEXT/TLS or arbitrary Docker config.
    return subprocess.run(
        [*DOCKER, *args], timeout=timeout, check=False,
        capture_output=True, text=True,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(Path.home())},
    )


def _write_once(path: Path, payload: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _fingerprint(mounts) -> tuple:
    validate_mount_plan(mounts)
    paths = (
        mounts.host_kis_shared, mounts.host_md06_ro, mounts.host_md08_progress,
        mounts.host_kis_appkey, mounts.host_kis_appsecret,
    )
    result = []
    for path in paths:
        item = path.lstat()
        result.append((str(path), item.st_dev, item.st_ino, item.st_mode,
                       item.st_uid, item.st_gid))
    if len({(x[1], x[2]) for x in result}) != len(result):
        raise OneshotError("MD08_C5D_MOUNT_INODE_ALIAS")
    return tuple(result)


def _verify_synthetic_credentials(mounts) -> None:
    for path, expected in ((mounts.host_kis_appkey, b"synthetic-appkey"),
                           (mounts.host_kis_appsecret, b"synthetic-appsecret")):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            item = os.fstat(fd)
            if (not stat.S_ISREG(item.st_mode) or item.st_nlink != 1
                    or item.st_uid != os.geteuid() or stat.S_IMODE(item.st_mode) != 0o600
                    or os.read(fd, 64) != expected):
                raise OneshotError("MD08_C5D_SYNTHETIC_CREDENTIAL_INVALID")
        finally:
            os.close(fd)


def _assert_safe_parent(parent: Path) -> None:
    if not parent.is_absolute() or parent.resolve(strict=True) != parent or not parent.is_dir():
        raise OneshotError("MD08_C5D_SCRATCH_PARENT_INVALID")
    info = parent.lstat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise OneshotError("MD08_C5D_SCRATCH_PARENT_NOT_PRIVATE")
    home = Path.home().resolve()
    for forbidden in (home / ".config" / "folio-sentry",
                      home / ".local" / "state" / "folio-sentry",
                      home / "folio-sentry"):
        if parent == forbidden or forbidden in parent.parents:
            raise OneshotError("MD08_C5D_OPS_SCRATCH_FORBIDDEN")


def _inspect_mapping(value: object) -> dict:
    if not isinstance(value, dict):
        raise OneshotError("MD08_C5D_INSPECT_INVALID")
    return value


def _container_state(item: dict) -> dict:
    state = _inspect_mapping(item.get("State"))
    if state.get("Status") not in ("created", "running", "paused", "restarting",
                                   "removing", "exited", "dead"):
        raise OneshotError("MD08_C5D_INSPECT_INVALID")
    return state


def _container_identity(item: dict, plan, cid: str) -> None:
    labels = _inspect_mapping(_inspect_mapping(item.get("Config")).get("Labels"))
    if (item.get("Id") != cid or item.get("Name") != "/" + plan.container_name
            or item.get("Image") != plan.image_digest
            or any(labels.get(k) != v
                   for k, v in plan.labels.items())):
        raise OneshotError("MD08_C5D_CONTAINER_IDENTITY_MISMATCH")


def _assert_container_policy(item: dict, plan, *, relay_dir: Path | None = None) -> None:
    host = _inspect_mapping(item.get("HostConfig"))
    config = _inspect_mapping(item.get("Config"))
    restart = _inspect_mapping(host.get("RestartPolicy"))
    if (host.get("NetworkMode") != "none" or host.get("Privileged") is not False
            or host.get("ReadonlyRootfs") is not True or host.get("Init") is not False
            or host.get("CapDrop") != ["ALL"] or host.get("PortBindings")
            or host.get("PidMode") == "host" or host.get("IpcMode") == "host"
            or restart.get("Name") != "no"
            or config.get("User") != plan.user
            or config.get("Entrypoint") != ["python", "-m", "app.md08_c4b_entrypoint"]):
        raise OneshotError("MD08_C5D_CONTAINER_POLICY_MISMATCH")
    if relay_dir is not None:
        # Additional assertions for the new relay-enabled candidate.
        # Exact Docker metadata representation still needs MiniPC acceptance.
        if (host.get("SecurityOpt") != ["no-new-privileges:true"]
                or host.get("Memory") != 1024 ** 3
                or host.get("CpuQuota") != int(plan.cpu_quota)
                or host.get("PidsLimit") != plan.pids_limit
                or host.get("PublishAllPorts") is not False
                or host.get("CapAdd") not in (None, [])
                or host.get("Devices") not in (None, [])
                or host.get("DeviceRequests") not in (None, [])
                or host.get("DeviceCgroupRules") not in (None, [])
                or host.get("UsernsMode") not in ("", None)
                or host.get("UTSMode") not in ("", None)):
            raise OneshotError("MD08_C5D_CONTAINER_POLICY_MISMATCH")
    m = plan.mounts
    expected = {
        str(m.container_kis_state): (str(m.host_kis_shared), True),
        str(m.container_md06_ro): (str(m.host_md06_ro), False),
        str(m.container_md08_progress): (str(m.host_md08_progress), True),
        str(m.container_kis_appkey): (str(m.host_kis_appkey), False),
        str(m.container_kis_appsecret): (str(m.host_kis_appsecret), False),
    }
    if relay_dir is not None:
        expected[MOUNT_TARGET] = (str(relay_dir), False)
    actual = {}
    mounts = item.get("Mounts")
    if not isinstance(mounts, list):
        raise OneshotError("MD08_C5D_INSPECT_INVALID")
    for raw_mount in mounts:
        mount = _inspect_mapping(raw_mount)
        dest = mount.get("Destination")
        if not isinstance(dest, str):
            raise OneshotError("MD08_C5D_INSPECT_INVALID")
        if mount.get("Type") == "tmpfs" and dest == "/tmp":
            continue
        if (mount.get("Type") != "bind" or dest in actual
                or type(mount.get("RW")) is not bool):
            raise OneshotError("MD08_C5D_CONTAINER_MOUNT_MISMATCH")
        if dest == MOUNT_TARGET and (relay_dir is None or mount.get("Propagation") != "rprivate"):
            raise OneshotError("MD08_C5D_CONTAINER_MOUNT_MISMATCH")
        actual[dest] = (mount.get("Source"), mount.get("RW"))
    if actual != expected:
        raise OneshotError("MD08_C5D_CONTAINER_MOUNT_MISMATCH")


def _registry_root() -> Path:
    # Fixed per-user namespace, independent of scratch parent/run ID.
    # Provision this private directory explicitly during approved acceptance.
    return Path.home() / ".local" / "state" / "folio-sentry-md08-watchdog"


def _require_no_pending(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    # A malformed, empty or symlink journal is also unresolved.
    raise OneshotError("MD08_C5D2_UNRESOLVED_RUN")


def _clear_verified_pending(path: Path, identity: tuple[int, int]) -> None:
    current = path.lstat()
    if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
            or current.st_uid != os.geteuid() or stat.S_IMODE(current.st_mode) != 0o600
            or (current.st_dev, current.st_ino) != identity):
        raise OneshotError("MD08_C5D2_PENDING_IDENTITY_CHANGED")
    path.unlink()
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def execute_supervised_synthetic(
    *, parent: Path, image_id: str, expected_revision: str, run_id: str,
    hard_timeout_seconds: float = 30.0, now: datetime = QUIET,
    runner: Callable = _local_run, mono_clock: Callable[[], float] = time.monotonic,
    synthetic_relays: bool = False,
    protocol_fixture=None,
) -> WatchdogEvidence:
    """Hold a per-user registry flock before scratch setup through cleanup.

    Pending create intent survives process death and blocks every subsequent
    run through this supervisor, even with another run ID or scratch parent.
    Registry is separately provisioned, never implicitly created or repaired.
    """
    if type(synthetic_relays) is not bool:
        raise OneshotError("MD08_F2D2_SYNTHETIC_FLAG_INVALID")
    if protocol_fixture is not None:
        from app.md08_c5f4b_protocol import HostedProtocolFixture, require_ci_protocol
        require_ci_protocol()
        if (type(protocol_fixture) is not HostedProtocolFixture
                or type(protocol_fixture.progress_fault) is not bool
                or type(protocol_fixture.crash_phase) is not str
                or protocol_fixture.crash_phase not in ("", "before_commit", "after_commit")
                or (protocol_fixture.crash_phase and (protocol_fixture.progress_fault
                    or os.environ.get("FOLIOSENTRY_MD08F4C1_ISOLATED_CRASH_TEST") != "yes"))
                or (protocol_fixture.progress_fault and os.environ.get("FOLIOSENTRY_MD08F4B2_BOUNDARY_TEST") != "yes")
                or not synthetic_relays or runner is not _local_run
                or mono_clock is not time.monotonic):
            raise OneshotError("MD08_F4B1_FIXTURE_FORBIDDEN")
    # Actual child clocks must share the real host monotonic domain.
    if synthetic_relays and mono_clock is not time.monotonic:
        raise OneshotError("MD08_F2D2_CLOCK_DOMAIN_INVALID")
    started = mono_clock()
    budget = estimate_run_budget_seconds(hard_timeout_seconds)
    if type(started) not in (int, float) or not math.isfinite(started):
        raise OneshotError("MD08_C5D2_CLOCK_INVALID")
    registry = _registry_root()
    try:
        _assert_safe_parent(registry)
    except OSError as exc:
        raise OneshotError("MD08_C5D2_REGISTRY_UNAVAILABLE") from exc
    pending = registry / "pending.json"
    with hold_common_launcher_flock(registry):
        _require_no_pending(pending)
        return _execute_supervised_synthetic(
            parent=parent, image_id=image_id, expected_revision=expected_revision,
            run_id=run_id, hard_timeout_seconds=hard_timeout_seconds, now=now,
            runner=runner, mono_clock=mono_clock, started=started,
            deadline=started + budget, pending=pending, synthetic_relays=synthetic_relays,
            protocol_fixture=protocol_fixture,
        )


def _execute_supervised_synthetic(
    *, parent: Path, image_id: str, expected_revision: str, run_id: str,
    hard_timeout_seconds: float, now: datetime, runner: Callable,
    mono_clock: Callable[[], float], started: float, deadline: float, pending: Path,
    synthetic_relays: bool = False,
    protocol_fixture=None,
) -> WatchdogEvidence:
    """Create a fresh scratch workspace and supervise one synthetic worker.

    Image is prebuilt, pinned by ID and labeled for this exact run/revision.
    Unknown create result is never cleaned by name. Leave durable evidence
    for manual reconciliation. Docker daemon unavailability is not absence.
    No image deletion, automatic retry, production mount or live network.
    """
    if not MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED or MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED:
        raise OneshotError("MD08_C5D_OFFLINE_GATE_INVALID")
    validate_image_digest(image_id)
    if not _REV.fullmatch(expected_revision) or not _RUN.fullmatch(run_id):
        raise OneshotError("MD08_C5D_RUN_IDENTITY_INVALID")
    if protocol_fixture is not None:
        from app.md08_c5f4b_protocol import HostedProtocolFixture, require_ci_protocol
        require_ci_protocol()
        if (type(protocol_fixture) is not HostedProtocolFixture
                or type(protocol_fixture.progress_fault) is not bool
                or type(protocol_fixture.crash_phase) is not str
                or protocol_fixture.crash_phase not in ("", "before_commit", "after_commit")
                or (protocol_fixture.crash_phase and (protocol_fixture.progress_fault
                    or os.environ.get("FOLIOSENTRY_MD08F4C1_ISOLATED_CRASH_TEST") != "yes"))
                or (protocol_fixture.progress_fault and os.environ.get("FOLIOSENTRY_MD08F4B2_BOUNDARY_TEST") != "yes") or synthetic_relays is not True
                or runner is not _local_run or mono_clock is not time.monotonic):
            raise OneshotError("MD08_F4B1_FIXTURE_FORBIDDEN")
    _assert_safe_parent(parent)
    root, mounts, _ = prepare_scratch_workspace(parent, now=now)
    host_table = None
    if synthetic_relays:
        # Host admission requires enabled timers. Only scratch fixtures are
        # refreshed here; never touch actual systemd or production paths.
        kr_next, us_next = _valid_next_fires(now)
        host_table = _fake_show(now=now, kr_next=kr_next, us_next=us_next)
        host_table["foliosentry-backup.timer"].update(
            ActiveState="active", SubState="waiting", UnitFileState="enabled",
            NextElapseUSecRealtime=_usec(now + timedelta(hours=3)),
        )
        refresh_projection_and_observation(
            source_config_dir=root / "config", projection_dir=mounts.host_md06_ro,
            kis_shared_dir=mounts.host_kis_shared, lock_root=mounts.host_kis_shared,
            show=lambda unit: host_table[unit], now=now,
        )
    seed_progress_synthetic_sqlite(mounts.host_md08_progress)
    plan = build_oneshot_launch_plan(
        image_digest=image_id, approval_id=APPROVAL_ID, mounts=mounts,
        hard_timeout_seconds=hard_timeout_seconds, run_id=run_id,
        network_mode="none",
    )
    cid = None
    exit_code = None
    cleanup = False
    outcome = False
    reason = "MD08_C5D_NOT_STARTED"
    launch_deadline = deadline - CLEANUP_RESERVE_SECONDS
    pending_identity = None
    start_attempted = False
    relays = None
    relay_dir = root / "relay" if synthetic_relays else None
    # A fresh workspace cannot bypass a prior uncertain create for the
    # same run ID in this private parent. Never delete this journal here.
    intent = parent / f"md08c5d1-{run_id}.intent.json"
    evidence_path = root / "watchdog-result.json"

    last_clock = started
    clock_invalid = False

    def read_clock():
        nonlocal last_clock, clock_invalid
        value = mono_clock()
        if (clock_invalid or type(value) not in (int, float)
                or not math.isfinite(value) or value < last_clock):
            clock_invalid = True
            raise OneshotError("MD08_C5D2_CLOCK_INVALID")
        last_clock = value
        return value

    def require_time(until):
        remaining = until - read_clock()
        if not math.isfinite(remaining) or remaining <= 0:
            raise OneshotError("MD08_C5D_WATCHDOG_DEADLINE")
        return remaining

    def call(args, *, until=deadline, cap=5.0):
        nonlocal cid
        before = read_clock()
        command_deadline = min(until, before + cap)
        timeout = command_deadline - before
        if not math.isfinite(timeout) or timeout <= 0:
            raise OneshotError("MD08_C5D_WATCHDOG_DEADLINE")
        try:
            result = runner(args, timeout)
        except subprocess.TimeoutExpired as exc:
            raise OneshotError("MD08_C5D_DOCKER_TIMEOUT") from exc
        except OSError as exc:
            raise OneshotError("MD08_C5D_DOCKER_UNAVAILABLE") from exc
        if (type(getattr(result, "returncode", None)) is not int
                or not isinstance(getattr(result, "stdout", None), (str, type(None)))):
            raise OneshotError("MD08_C5D_DOCKER_RESPONSE_INVALID")
        if args[0] == "create" and result.returncode == 0:
            # Retain a known create result even if the runner returns late.
            # This is evidence, not permission to start; a valid exact ID
            # permits identity-checked cleanup within the remaining reserve.
            raw_id = (result.stdout or "").strip()
            if not _CID.fullmatch(raw_id):
                raise OneshotError("MD08_C5D_CREATE_ID_UNKNOWN")
            cid = raw_id
            _write_once(root / "watchdog-container-id.json", {
                "run_id": run_id, "container_id": cid, "image_id": image_id,
            })
        require_time(command_deadline)
        return result

    def checked(args, **kwargs):
        result = call(args, **kwargs)
        if result.returncode != 0:
            raise OneshotError("MD08_C5D_DOCKER_COMMAND_FAILED")
        return result.stdout or ""

    def inspect(ref, *, image=False, until=deadline):
        args = ["image", "inspect", ref] if image else ["container", "inspect", ref]
        try:
            rows = json.loads(checked(args, until=until))
            if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                raise ValueError
            return rows[0]
        except (ValueError, TypeError) as exc:
            raise OneshotError("MD08_C5D_INSPECT_INVALID") from exc

    def list_run(*, until=deadline, all_oneshot=False):
        label = f"{LABEL_PROJECT}=oneshot" if all_oneshot else f"{LABEL_RUN_ID}={run_id}"
        raw = checked(["ps", "-a", "--no-trunc", "--filter",
                       f"label={label}", "--format", "{{.ID}}"],
                      until=until)
        ids = raw.splitlines()
        if any(not _CID.fullmatch(x) for x in ids):
            raise OneshotError("MD08_C5D_RESIDUAL_QUERY_INVALID")
        return ids

    def admit_host():
        admission = validate_host_admission(
            mounts=mounts, run_budget_seconds=plan.run_budget_seconds,
            show=lambda unit: host_table[unit], wall_clock=lambda: now,
            mono_clock=mono_clock, outer_deadline_monotonic=deadline,
        )
        # This mode starts the outer clock before scratch creation. Admission
        # must never grant a later deadline or create a second independent one.
        if admission.deadline_monotonic != deadline:
            raise OneshotError("MD08_F2D4_HOST_DEADLINE_MISMATCH")
        require_time(launch_deadline)
        return admission.snapshot

    with hold_common_launcher_flock(mounts.host_md08_progress):
        try:
            pinned = _fingerprint(mounts)
            _verify_synthetic_credentials(mounts)
            image = inspect(image_id, image=True, until=launch_deadline)
            image_config = _inspect_mapping(image.get("Config"))
            labels = _inspect_mapping(image_config.get("Labels"))
            if (image.get("Id") != image_id
                    or labels.get(LABEL_PROJECT) != "oneshot"
                    or labels.get(LABEL_RUN_ID) != run_id
                    or labels.get(LABEL_POLICY) != plan.labels[LABEL_POLICY]
                    or labels.get("org.opencontainers.image.revision") != expected_revision
                    or image_config.get("Entrypoint") !=
                    ["python", "-m", "app.md08_c4b_entrypoint"]):
                raise OneshotError("MD08_C5D_IMAGE_IDENTITY_MISMATCH")
            if list_run(until=launch_deadline, all_oneshot=True) or list_run(until=launch_deadline):
                raise OneshotError("MD08_C5D_RESIDUAL_RUN_BLOCKED")
            snap = (admit_host() if synthetic_relays else load_and_bind_linked_snapshot_for_worker(
                projection_dir=mounts.host_md06_ro, kis_shared_dir=mounts.host_kis_shared,
                now=now, run_budget_seconds=plan.run_budget_seconds,
            ))
            digest = snapshot_digest(snap)
            argv = docker_run_argv(
                plan, linked_snapshot_digest=digest, allow_synthetic_harness=True,
                synthetic_wall_clock=now.isoformat(),
            )
            # Separate create/start; the known ID is retained even if the
            # attached client is killed. No --rm or remote image pull.
            if relay_dir is not None:
                # The new directory is inside the fresh scratch root only.
                # No comma/newline/quote or Docker socket aliases in mount argv.
                if any(c in str(relay_dir) for c in (",", "\n", "\r", "\x00", '"')) or "docker.sock" in str(relay_dir):
                    raise OneshotError("MD08_F2D2_MOUNT_INVALID")
                image_index = argv.index(image_id)
                mount_args = ["--mount", f"type=bind,src={relay_dir},dst={MOUNT_TARGET},readonly=true,bind-propagation=rprivate"]
                if protocol_fixture is None:
                    # Preserve the original synthetic relay argv exactly.
                    argv[image_index:image_index] = [
                        *mount_args, "-e", f"{ENV_SYNTHETIC_RELAY_PROBE}=yes",
                        "-e", f"{ENV_HOST_DEADLINE_MONOTONIC}={deadline}",
                    ]
                else:
                    argv[image_index:image_index] = [
                        *mount_args, "-e", f"{ENV_HOST_DEADLINE_MONOTONIC}={deadline}",
                    ]
                    # No byte probe to a real protocol socket. Explicit CI
                    # flags only, same read-only relay mount, no extra paths.
                    from app.md08_c5f4b_protocol import ENV_PROTOCOL
                    token_flag = "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED=yes"
                    if argv.count(token_flag) != 1:
                        raise OneshotError("MD08_F4B1_TOKEN_FLAG_INVALID")
                    argv[argv.index(token_flag)] = "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED=no"
                    image_index = argv.index(image_id)
                    argv[image_index:image_index] = [
                        "-e", "GITHUB_ACTIONS=true",
                        "-e", "RUNNER_ENVIRONMENT=github-hosted",
                        "-e", "FOLIOSENTRY_MD08F2C2_ISOLATED_DB_TEST=yes",
                        "-e", "FOLIOSENTRY_MD08F2D3_ISOLATED_PROTOCOL_TEST=yes",
                        "-e", "FOLIOSENTRY_MD08F3B2_ISOLATED_TLS_TEST=yes",
                        "-e", f"{ENV_PROTOCOL}=yes",
                    ]
                    if protocol_fixture.progress_fault is True:
                        from app.md08_c5f4b_protocol import ENV_PROGRESS_FAULT, ENV_BOUNDARY_TEST
                        argv[argv.index(image_id):argv.index(image_id)] = [
                            "-e", f"{ENV_BOUNDARY_TEST}=yes", "-e", f"{ENV_PROGRESS_FAULT}=yes",
                        ]
                    if protocol_fixture.crash_phase:
                        from app.md08_c5f4b_protocol import ENV_CRASH_TEST, ENV_CRASH_PHASE
                        argv[argv.index(image_id):argv.index(image_id)] = [
                            "-e", f"{ENV_CRASH_TEST}=yes",
                            "-e", f"{ENV_CRASH_PHASE}={protocol_fixture.crash_phase}",
                        ]
            create_args = ["create", "--pull=never", "--init=false"] + [
                x for x in argv[2:] if x != "--rm"
            ]
            if _fingerprint(mounts) != pinned:
                raise OneshotError("MD08_C5D_MOUNT_IDENTITY_CHANGED")
            try:
                _write_once(intent, {"run_id": run_id, "image_id": image_id,
                                     "name": plan.container_name, "revision": expected_revision,
                                     "scratch": str(root)})
            except FileExistsError as exc:
                raise OneshotError("MD08_C5D_PRIOR_RUN_INTENT") from exc
            # Persist global pending before Docker can observe a create.
            _write_once(pending, {"schema": "MD08C5D2_PENDING_V1",
                                  "run_id": run_id, "image_id": image_id,
                                  "name": plan.container_name,
                                  "revision": expected_revision, "scratch": str(root),
                                  "synthetic_relays": synthetic_relays})
            info = pending.lstat()
            pending_identity = (info.st_dev, info.st_ino)
            if relay_dir is not None:
                require_time(launch_deadline)
                relay_dir.mkdir(mode=0o700)
                if protocol_fixture is None:
                    relays = RelayChildren(relay_dir, deadline=launch_deadline)
                    relays.start()
                    _write_once(root / "watchdog-relays.json", {
                        "run_id": run_id,
                        "children": {name: {"pid": proc.pid, "socket": list(relays.identities[name])}
                                     for name, proc in relays.children.items()},
                    })
                else:
                    # Pending and local scratch lock already durable. The
                    # fixture provisions one exact synthetic scope only now.
                    relays = protocol_fixture
                    evidence = relays.start(directory=relay_dir, mounts=mounts,
                                             now=now, deadline=launch_deadline, digest=digest)
                    _write_once(root / "watchdog-relays.json", {
                        "run_id": run_id, "protocol_fixture": True, "sockets": evidence,
                    })
                relays.assert_ready()
                if snapshot_digest(admit_host()) != digest:
                    raise OneshotError("MD08_C5C2_HOST_SNAPSHOT_CHANGED")
                require_time(launch_deadline)
            checked(create_args, until=launch_deadline)
            if cid is None:
                raise OneshotError("MD08_C5D_CREATE_ID_UNKNOWN")
            item = inspect(cid, until=launch_deadline)
            _container_identity(item, plan, cid)
            _assert_container_policy(item, plan, relay_dir=relay_dir)
            if _container_state(item)["Status"] != "created":
                raise OneshotError("MD08_C5D_CONTAINER_STATE_INVALID")
            if _fingerprint(mounts) != pinned:
                raise OneshotError("MD08_C5D_MOUNT_IDENTITY_CHANGED")
            _verify_synthetic_credentials(mounts)
            load_and_bind_linked_snapshot_for_worker(
                projection_dir=mounts.host_md06_ro, kis_shared_dir=mounts.host_kis_shared,
                now=now, run_budget_seconds=plan.run_budget_seconds, expected_digest=digest,
            )
            # Reinspect immediately before start after all other admission
            # work. A changed identity/policy/state cannot reach start.
            item = inspect(cid, until=launch_deadline)
            _container_identity(item, plan, cid)
            _assert_container_policy(item, plan, relay_dir=relay_dir)
            if _container_state(item)["Status"] != "created":
                raise OneshotError("MD08_C5D_CONTAINER_STATE_INVALID")
            if _fingerprint(mounts) != pinned:
                raise OneshotError("MD08_C5D_MOUNT_IDENTITY_CHANGED")
            _verify_synthetic_credentials(mounts)
            load_and_bind_linked_snapshot_for_worker(
                projection_dir=mounts.host_md06_ro, kis_shared_dir=mounts.host_kis_shared,
                now=now, run_budget_seconds=plan.run_budget_seconds, expected_digest=digest,
            )
            # Bound the attached client; cleanup always targets a verified
            # ID, even when timeout leaves the daemon-side container alive.
            if relays is not None:
                if snapshot_digest(admit_host()) != digest:
                    raise OneshotError("MD08_C5C2_HOST_SNAPSHOT_CHANGED")
                if _fingerprint(mounts) != pinned:
                    raise OneshotError("MD08_C5D_MOUNT_IDENTITY_CHANGED")
                _verify_synthetic_credentials(mounts)
                relays.assert_ready()
            # Set before the daemon call: a failed/late attached client is
            # not proof that no HTTP or DB commit occurred.
            start_attempted = True
            run = call(["start", "-a", cid], until=launch_deadline, cap=plan.run_budget_seconds)
            exit_code = run.returncode
            if protocol_fixture is not None:
                # Fixed-code child evidence only; never dump raw container
                # output, SQL, payload, trace, credentials or environment.
                for line in (run.stdout or "").splitlines():
                    if (re.fullmatch(r"MD08C3_(?:F4B[12]_[A-Z_]+=(?:YES|[0-9]+)|ERROR=MD08_[A-Z0-9_:]+)", line)
                            or line == "MD08C4B_STATUS=F4B1_SEEDED_JOB_BOUND"
                            or re.fullmatch(r"MD08C4B_ERROR=MD08_[A-Z0-9_:]+",line)
                            or re.fullmatch(r"MD08C4B_STATUS=ONESHOT_SUPERVISOR_DONE EXIT=-?[0-9]+ TIMEOUT=(?:yes|no) GROUP_EXITED=(?:yes|no) SNAPSHOT_BOUND=yes",line)):
                        print(line,flush=True)
            outcome = any(line.startswith("MD08C3_STATUS=EMPTY_ADVANCED_UNVERIFIED ")
                          and line.endswith("SYNTHETIC=yes")
                          for line in (run.stdout or "").splitlines())
            item = inspect(cid, until=launch_deadline)
            _container_identity(item, plan, cid)
            _assert_container_policy(item, plan, relay_dir=relay_dir)
            state = _container_state(item)
            if (state["Status"] != "exited" or type(state.get("ExitCode")) is not int
                    or state.get("ExitCode") != exit_code):
                raise OneshotError("MD08_C5D_CONTAINER_EXIT_UNVERIFIED")
            if relays is not None:
                if protocol_fixture is None:
                    relays.assert_ready()
                    outcome = outcome and PROBE_MARKER in (run.stdout or "").splitlines()
                else:
                    # Observe actual committed row/progress/terminal evidence
                    # before classifying success; a child assertion alone
                    # never suffices. A failed exit is not a normal commit.
                    outcome = exit_code == 0 and relays.verify_outcome(run.stdout or "") is True
            reason = "PASS" if exit_code == 0 and outcome else "MD08_C5D_WORKER_FAILED"
        except (OneshotError, RelayError) as exc:
            reason = str(exc)
        except OSError:
            reason = "MD08_C5D_LOCAL_IO_FAILED"
        finally:
            if cid is not None:
                try:
                    item = inspect(cid)
                    _container_identity(item, plan, cid)
                    status = _container_state(item)["Status"]
                    cmd = ["rm", cid] if status in ("created", "exited") else ["rm", "-f", cid]
                    checked(cmd)
                    # Verify using a successful full-ID query, not an
                    # arbitrary nonzero inspect response or short prefix.
                    remaining = checked(["ps", "-a", "--no-trunc", "--format", "{{.ID}}"]).splitlines()
                    if (any(not _CID.fullmatch(x) for x in remaining) or cid in remaining
                            or list_run() or list_run(all_oneshot=True)):
                        raise OneshotError("MD08_C5D_RESIDUAL_CONTAINER")
                    require_time(deadline)
                    cleanup = True
                except (OneshotError, OSError):
                    reason = "MD08_C5D_CLEANUP_REVIEW_REQUIRED"
            if relays is not None:
                relay_clean = relays.close(deadline=deadline)
                if relay_clean is not True:
                    cleanup = False
                    reason = "MD08_C5D_CLEANUP_REVIEW_REQUIRED"
                # No create ID is NOT proof no container was created.
                # Preserve pending even on verified relay-only teardown.
                _write_once(root / "watchdog-relay-cleanup.json", {
                    "run_id": run_id, "cleanup_verified": relay_clean,
                })
            try:
                require_time(deadline)
            except OneshotError:
                cleanup = False
                reason = "MD08_C5D_CLEANUP_REVIEW_REQUIRED" if pending_identity is not None else reason
            evidence = WatchdogEvidence(
                str(root), run_id, image_id, cid, exit_code, cleanup, outcome,
                last_clock - started, reason,
            )
            _write_once(evidence_path, asdict(evidence))
            # Only a verified cleanup with durable result can release pending.
            # A failure writing evidence or removing the journal propagates;
            # never fabricate successful reconciliation.
            reconciliation_required = (protocol_fixture is not None
                                       and start_attempted and not (outcome and reason == "PASS"))
            if pending_identity is not None and reconciliation_required:
                # Resource cleanup does not reconcile an attempted request
                # or a DB commit without durable progress. Keep global
                # pending even if all containers/sessions are gone.
                _write_once(root / "watchdog-reconciliation.json", {
                    "run_id": run_id, "start_attempted": True,
                    "cleanup_verified": cleanup, "reason": reason,
                    "automatic_retry_allowed": False,
                })
            if pending_identity is not None and cleanup and not reconciliation_required:
                require_time(deadline)
                _clear_verified_pending(pending, pending_identity)
    return evidence
