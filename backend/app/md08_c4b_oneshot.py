"""MD08C4-B: dedicated oneshot collector contracts (offline / default OFF).

Plans host launcher args, validates mount path identity before any mutation,
binds projection+ops-link+observation into one snapshot, and keeps real ops
launcher execution blocked in this PR.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Iterator, Literal, Mapping

from app.md08_execution_safety import MD06_HEADROOM_SECONDS
from app.md08_md06_fs_contract import (
    FsContractError,
    parse_schedule_bytes,
    private_mode,
    resolve_real_dir,
)
from app.md08_md06_observation_writer import (
    BackupGuardSnapshot,
    ObservationWriterError,
    assert_backup_observation_allows,
    backup_blocks_md08,
)
from app.md08_md06_ops_refresh import (
    OPS_LINK_FILENAME,
    OpsLink,
    OpsRefreshError,
    read_ops_link,
)
from app.md08_md06_ro_projection import (
    Md06RoProjectionError,
    ProjectionGeneration,
    read_projection_generation,
)
from app.md08_path_contracts import (
    FORBIDDEN_CONTAINER_PREFIXES,
    PathContractError,
    assert_split_roots,
    container_layout,
    reject_forbidden_container_path,
)
from app.md08_process_isolation import (
    C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD,
    DEFAULT_HARD_TIMEOUT_SECONDS,
    MAX_HARD_TIMEOUT_SECONDS,
)

POLICY_VERSION = "MD08C4B_ONESHOT_V1"
# This Draft does not authorize real MiniPC docker run. Flip only in C4-C/D
# activation after harness PASS + owner approval.
MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED: Literal[True] = True
MD08C4B_DOCKER_EXEC_COLLECT_WINDOW_STILL_BLOCKED: Literal[True] = True
COLLECTOR_CONTAINER_NAME = "foliosentry-md08-collector"
COLLECTOR_COMPOSE_SERVICE = "md08-collector"
IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
RUN_ID_RE = re.compile(r"^[0-9a-f]{16,32}$")
LABEL_PROJECT = "foliosentry.md08c4b"
LABEL_RUN_ID = "foliosentry.md08c4b.run_id"
LABEL_IMAGE = "foliosentry.md08c4b.image"
LABEL_POLICY = "foliosentry.md08c4b.policy"
COMMON_LAUNCHER_LOCK_NAME = "md08c4b-launcher.lock"
MAX_OBS_BYTES = 16_384
DEFAULT_OBSERVATION_MAX_AGE = timedelta(seconds=60)
TERM_GRACE_SEC = 5.0
KILL_WAIT_SEC = 15.0
# Outer docker stop budget must cover inner hard timeout + TERM grace + KILL wait.
DOCKER_STOP_TIMEOUT_SEC = int(MAX_HARD_TIMEOUT_SECONDS) + int(TERM_GRACE_SEC) + int(KILL_WAIT_SEC)
# Whole run wall budget must leave MD06 headroom (seconds).
MAX_RUN_BUDGET_SECONDS = float(MD06_HEADROOM_SECONDS) - 1.0
# ENTRYPOINT is fixed in Dockerfile.md08c4b; docker run supplies only these args.
ENTRYPOINT_MODULE = "app.md08_c4b_entrypoint"
# Digested linked ops snapshot bound into the oneshot container — worker must
# not reload a different snapshot after PID1 validation.
ENV_LINKED_SNAPSHOT_DIGEST = "FOLIOSENTRY_MD08_C4B_LINKED_SNAPSHOT_DIGEST"
ENV_RUN_BUDGET_SECONDS = "FOLIOSENTRY_MD08_C4B_RUN_BUDGET_SECONDS"
# Ops launcher unlock is C5 (not C4-C synthetic verification).
MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5: Literal[True] = True


class OneshotError(RuntimeError):
    """Fixed error code only."""


@dataclass(frozen=True, slots=True)
class LinkedOpsSnapshot:
    """One validated generation + ops-link + observation written_at pair."""

    generation: ProjectionGeneration
    ops_link: OpsLink
    observation_written_at: datetime
    observation_raw: bytes
    schedule_payload: bytes
    last_kr_payload: bytes
    last_us_payload: bytes


@dataclass(frozen=True, slots=True)
class MountPlan:
    host_kis_shared: Path
    host_md06_ro: Path
    host_md08_progress: Path
    host_kis_appkey: Path
    host_kis_appsecret: Path
    container_kis_state: Path
    container_md06_ro: Path
    container_md08_progress: Path
    container_kis_appkey: Path
    container_kis_appsecret: Path


@dataclass(frozen=True, slots=True)
class OneshotLaunchPlan:
    run_id: str
    container_name: str
    image_digest: str
    approval_id: str
    hard_timeout_seconds: float
    docker_stop_timeout_seconds: int
    run_budget_seconds: float
    mounts: MountPlan
    network_mode: Literal["none"] | Literal["bridge"]
    restart: Literal["no"]
    user: str
    read_only_rootfs: Literal[True]
    cap_drop: tuple[str, ...]
    security_opt: tuple[str, ...]
    cpu_quota: str
    memory: str
    pids_limit: int
    labels: Mapping[str, str]
    ops_execution_blocked: Literal[True]
    live_https_activation_required: Literal[True]
    reference_only: Literal[True] = True
    trade_signal: None = None
    alert_allowed: Literal[False] = False


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise OneshotError("MD08_C4B_INVALID_CLOCK")
    return now


def _reject_forbidden(path: Path) -> Path:
    try:
        return reject_forbidden_container_path(path)
    except PathContractError as exc:
        raise OneshotError(str(exc)) from exc


def validate_existing_private_dir(path: Path, *, code: str) -> Path:
    """Validate dir identity BEFORE mkdir/invalidation/cleanup."""
    if not isinstance(path, Path) or not path.is_absolute():
        raise OneshotError(f"{code}_NOT_ABSOLUTE")
    try:
        info = path.lstat()
    except OSError as exc:
        raise OneshotError(f"{code}_MISSING") from exc
    if stat.S_ISLNK(info.st_mode):
        raise OneshotError(f"{code}_SYMLINK")
    if not private_mode(info, stat.S_ISDIR, 0o700):
        raise OneshotError(f"{code}_PERMS_INVALID")
    return path


def validate_existing_private_file(path: Path, *, code: str, max_bytes: int) -> Path:
    if not isinstance(path, Path) or not path.is_absolute():
        raise OneshotError(f"{code}_NOT_ABSOLUTE")
    try:
        info = path.lstat()
    except OSError as exc:
        raise OneshotError(f"{code}_MISSING") from exc
    if stat.S_ISLNK(info.st_mode):
        raise OneshotError(f"{code}_SYMLINK")
    if not private_mode(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
        raise OneshotError(f"{code}_PERMS_INVALID")
    if info.st_size > max_bytes:
        raise OneshotError(f"{code}_TOO_LARGE")
    return path


def validate_mount_plan(mounts: MountPlan) -> MountPlan:
    """Path identity checks only — never creates or deletes files."""
    for path in (
        mounts.host_kis_shared, mounts.host_md06_ro, mounts.host_md08_progress,
        mounts.host_kis_appkey, mounts.host_kis_appsecret,
    ):
        if not isinstance(path, Path) or not path.is_absolute():
            raise OneshotError("MD08_C5D_MOUNT_PATH_INVALID")
        try:
            # Preserve the caller's lexical path: do not erase symlink
            # evidence before checking it (including ancestor components).
            if path.resolve(strict=True) != path:
                raise OneshotError("MD08_C5D_MOUNT_SYMLINK_OR_ALIAS")
        except (OSError, RuntimeError) as exc:
            if isinstance(exc, OneshotError):
                raise
            # Keep specific existing missing-path error codes below.
            if isinstance(exc, FileNotFoundError):
                continue
            raise OneshotError("MD08_C5D_MOUNT_PATH_INVALID") from exc
        if any(c in str(path) for c in (",", "\n", "\r", "\x00", '"')):
            raise OneshotError("MD08_C5D_MOUNT_PATH_INVALID")
    for path in (
        mounts.container_kis_state,
        mounts.container_md06_ro,
        mounts.container_md08_progress,
        mounts.container_kis_appkey,
        mounts.container_kis_appsecret,
    ):
        _reject_forbidden(path)
    for prefix in FORBIDDEN_CONTAINER_PREFIXES:
        for candidate in (
            str(mounts.host_kis_shared),
            str(mounts.host_md06_ro),
            str(mounts.host_md08_progress),
        ):
            if candidate.startswith(prefix):
                raise OneshotError("MD08_C4A_FORBIDDEN_PATH")
    validate_existing_private_dir(mounts.host_kis_shared, code="MD08_C4B_KIS_SHARED")
    validate_existing_private_dir(mounts.host_md06_ro, code="MD08_C4B_MD06_RO")
    validate_existing_private_dir(mounts.host_md08_progress, code="MD08_C4B_PROGRESS")
    validate_existing_private_file(
        mounts.host_kis_appkey, code="MD08_C4B_APPKEY", max_bytes=4096,
    )
    validate_existing_private_file(
        mounts.host_kis_appsecret, code="MD08_C4B_APPSECRET", max_bytes=4096,
    )
    try:
        assert_split_roots(mounts.host_kis_shared, mounts.host_md06_ro)
    except PathContractError as exc:
        raise OneshotError(str(exc)) from exc
    # Progress / lock / projection must not alias or nest.
    try:
        triples = (
            (mounts.host_kis_shared, mounts.host_md06_ro, "MD08_C4A_SPLIT_ROOTS_REQUIRED"),
            (mounts.host_md08_progress, mounts.host_kis_shared, "MD08_C4B_PROGRESS_PATH_ALIAS"),
            (mounts.host_md08_progress, mounts.host_md06_ro, "MD08_C4B_PROGRESS_PATH_ALIAS"),
        )
        for left, right, code in triples:
            a = resolve_real_dir(left)
            b = resolve_real_dir(right)
            if a == b:
                raise OneshotError(code)
            try:
                a.relative_to(b)
                raise OneshotError("MD08_C4B_PATH_NESTED")
            except ValueError:
                pass
            try:
                b.relative_to(a)
                raise OneshotError("MD08_C4B_PATH_NESTED")
            except ValueError:
                pass
    except FsContractError as exc:
        raise OneshotError(str(exc)) from exc
    layout = container_layout()
    if mounts.container_kis_state != layout.kis_shared:
        raise OneshotError("MD08_C4B_CONTAINER_KIS_STATE_MISMATCH")
    if mounts.container_md06_ro != layout.md06_ro:
        raise OneshotError("MD08_C4B_CONTAINER_MD06_RO_MISMATCH")
    if mounts.container_md08_progress != layout.md08_progress:
        raise OneshotError("MD08_C4B_CONTAINER_PROGRESS_MISMATCH")
    if mounts.container_kis_appkey != layout.kis_appkey:
        raise OneshotError("MD08_C4B_CONTAINER_APPKEY_MISMATCH")
    if mounts.container_kis_appsecret != layout.kis_appsecret:
        raise OneshotError("MD08_C4B_CONTAINER_APPSECRET_MISMATCH")
    return mounts


def _read_observation_bytes(path: Path) -> tuple[bytes, datetime]:
    validate_existing_private_file(path, code="MD08_C4B_OBS", max_bytes=MAX_OBS_BYTES)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not private_mode(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
                raise OneshotError("MD08_C4B_OBS_PERMS_INVALID")
            raw = os.read(fd, MAX_OBS_BYTES + 1)
        finally:
            os.close(fd)
    except OSError as exc:
        raise OneshotError("MD08_C4B_OBS_READ_FAILED") from exc
    if len(raw) > MAX_OBS_BYTES:
        raise OneshotError("MD08_C4B_OBS_TOO_LARGE")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise OneshotError("MD08_C4B_OBS_INVALID") from exc
    if not isinstance(data, dict) or data.get("schema") != "MD08C3_MD06_OBS_FILE_V1":
        raise OneshotError("MD08_C4B_OBS_INVALID")
    written_raw = data.get("written_at")
    if not isinstance(written_raw, str):
        raise OneshotError("MD08_C4B_OBS_INVALID")
    try:
        written = datetime.fromisoformat(written_raw)
    except ValueError as exc:
        raise OneshotError("MD08_C4B_OBS_INVALID") from exc
    if written.tzinfo is None or written.utcoffset() is None:
        raise OneshotError("MD08_C4B_OBS_INVALID")
    if "KR" not in data or "US" not in data:
        raise OneshotError("MD08_C4B_OBS_INVALID")
    return raw, written


def load_linked_ops_snapshot(
    *,
    projection_dir: Path,
    kis_shared_dir: Path,
    now: datetime,
    observation_max_age: timedelta = DEFAULT_OBSERVATION_MAX_AGE,
) -> LinkedOpsSnapshot:
    """Validate generation + ops-link + observation as one same-generation set.

    Consumes generation payloads returned by the validated read — no second
    disk re-read mix for schedule/last-status.
    """
    now_a = _require_aware(now)
    validate_existing_private_dir(projection_dir, code="MD08_C4B_MD06_RO")
    validate_existing_private_dir(kis_shared_dir, code="MD08_C4B_KIS_SHARED")
    try:
        generation = read_projection_generation(projection_dir, now=now_a)
        link = read_ops_link(kis_shared_dir)
    except (Md06RoProjectionError, OpsRefreshError) as exc:
        raise OneshotError(str(exc)) from exc
    if link.projection_generation_id != generation.generation_id:
        raise OneshotError("MD08_C4B_OPS_LINK_GENERATION_MISMATCH")
    obs_path = kis_shared_dir / "md06-host-observation.json"
    obs_raw, obs_written = _read_observation_bytes(obs_path)
    if link.observation_written_at != obs_written:
        raise OneshotError("MD08_C4B_OPS_LINK_OBS_MISMATCH")
    age = now_a - obs_written
    if age < timedelta(0) or age > observation_max_age:
        raise OneshotError("MD08_C4B_OBS_STALE")
    # Re-check link after observation read to reduce TOCTOU mix.
    try:
        link2 = read_ops_link(kis_shared_dir)
    except OpsRefreshError as exc:
        raise OneshotError(str(exc)) from exc
    if link2 != link:
        raise OneshotError("MD08_C4B_OPS_LINK_RACE")
    return LinkedOpsSnapshot(
        generation=generation,
        ops_link=link2,
        observation_written_at=obs_written,
        observation_raw=obs_raw,
        schedule_payload=generation.payloads["md06-schedule.json"],
        last_kr_payload=generation.payloads["md06-last-KR.json"],
        last_us_payload=generation.payloads["md06-last-US.json"],
    )


def estimate_run_budget_seconds(hard_timeout_seconds: float) -> float:
    timeout = float(hard_timeout_seconds)
    if not math.isfinite(timeout) or timeout <= 0 or timeout > MAX_HARD_TIMEOUT_SECONDS:
        raise OneshotError("MD08_C4B_HARD_TIMEOUT_INVALID")
    budget = timeout + TERM_GRACE_SEC + KILL_WAIT_SEC + 30.0
    if budget >= MD06_HEADROOM_SECONDS:
        raise OneshotError("MD08_C4B_RUN_BUDGET_EXCEEDS_MD06_HEADROOM")
    if budget > MAX_RUN_BUDGET_SECONDS:
        raise OneshotError("MD08_C4B_RUN_BUDGET_EXCEEDS_MD06_HEADROOM")
    return budget


def assert_md06_headroom_allows(
    *,
    now: datetime,
    next_pressure_at: datetime | None,
    run_budget_seconds: float,
) -> None:
    """Immediate pre-start MD06 headroom check (C4-B required)."""
    now_a = _require_aware(now)
    if not math.isfinite(run_budget_seconds) or run_budget_seconds <= 0:
        raise OneshotError("MD08_C5C2_RUN_BUDGET_INVALID")
    if run_budget_seconds >= MD06_HEADROOM_SECONDS:
        raise OneshotError("MD08_C4B_RUN_BUDGET_EXCEEDS_MD06_HEADROOM")
    if next_pressure_at is None:
        return
    pressure = _require_aware(next_pressure_at)
    remaining = (pressure - now_a).total_seconds()
    if remaining < MD06_HEADROOM_SECONDS:
        raise OneshotError("MD08_MD06_HEADROOM_INSUFFICIENT")
    if remaining < run_budget_seconds + 1.0:
        raise OneshotError("MD08_C4B_RUN_BUDGET_VS_PRESSURE")


def new_run_id() -> str:
    return secrets.token_hex(16)


def validate_image_digest(image_digest: str) -> str:
    if not isinstance(image_digest, str) or IMAGE_DIGEST_RE.fullmatch(image_digest) is None:
        raise OneshotError("MD08_C4B_IMAGE_DIGEST_INVALID")
    return image_digest


def validate_approval_id(approval_id: str) -> str:
    if not isinstance(approval_id, str) or not approval_id or len(approval_id) > 128:
        raise OneshotError("MD08_C4B_APPROVAL_INVALID")
    return approval_id


def build_oneshot_launch_plan(
    *,
    image_digest: str,
    approval_id: str,
    mounts: MountPlan,
    hard_timeout_seconds: float = DEFAULT_HARD_TIMEOUT_SECONDS,
    network_mode: Literal["none", "bridge"] = "none",
    run_id: str | None = None,
    uid: int | None = None,
    gid: int | None = None,
) -> OneshotLaunchPlan:
    # Offline plan only. A Docker bridge is not a KIS-only egress policy.
    if network_mode != "none":
        raise OneshotError("MD08_C5D2_LIVE_NETWORK_BLOCKED")
    digest = validate_image_digest(image_digest)
    approval = validate_approval_id(approval_id)
    validated = validate_mount_plan(mounts)
    budget = estimate_run_budget_seconds(hard_timeout_seconds)
    rid = run_id or new_run_id()
    if RUN_ID_RE.fullmatch(rid) is None:
        raise OneshotError("MD08_C4B_RUN_ID_INVALID")
    user_uid = os.geteuid() if uid is None else int(uid)
    user_gid = os.getegid() if gid is None else int(gid)
    if user_uid == 0 or user_gid == 0:
        raise OneshotError("MD08_C4B_ROOT_FORBIDDEN")
    labels = {
        LABEL_PROJECT: "oneshot",
        LABEL_RUN_ID: rid,
        LABEL_IMAGE: digest,
        LABEL_POLICY: POLICY_VERSION,
        "foliosentry.md08c4b.service": COLLECTOR_COMPOSE_SERVICE,
    }
    return OneshotLaunchPlan(
        run_id=rid,
        container_name=f"{COLLECTOR_CONTAINER_NAME}-{rid[:12]}",
        image_digest=digest,
        approval_id=approval,
        hard_timeout_seconds=float(hard_timeout_seconds),
        docker_stop_timeout_seconds=DOCKER_STOP_TIMEOUT_SEC,
        run_budget_seconds=budget,
        mounts=validated,
        network_mode=network_mode,
        restart="no",
        user=f"{user_uid}:{user_gid}",
        read_only_rootfs=True,
        cap_drop=("ALL",),
        security_opt=("no-new-privileges:true",),
        cpu_quota="50000",
        # 512m OOMs when PID1 + isolated worker both import the full app.
        memory="1g",
        pids_limit=128,
        labels=labels,
        ops_execution_blocked=True,
        live_https_activation_required=True,
    )


def entrypoint_argv(
    plan: OneshotLaunchPlan,
    *,
    allow_synthetic_harness: bool = False,
) -> list[str]:
    """Args after image — Dockerfile ENTRYPOINT already runs the module."""
    args = [
        "--confirm-owner-command",
        "--approval-id", plan.approval_id,
        "--hard-timeout-seconds", str(int(plan.hard_timeout_seconds)),
    ]
    if allow_synthetic_harness:
        args.append("--allow-synthetic-harness")
    return args


def docker_run_argv(
    plan: OneshotLaunchPlan,
    *,
    linked_snapshot_digest: str,
    allow_synthetic_harness: bool = False,
    synthetic_wall_clock: str | None = None,
    host_deadline_monotonic: float | None = None,
) -> list[str]:
    """Pure argv builder — does not execute Docker.

    Image ENTRYPOINT is ``python -m app.md08_c4b_entrypoint``; only argparse
    flags follow the image digest (no duplicated ``python -m``).
    """
    if plan.network_mode != "none":
        raise OneshotError("MD08_C5D2_LIVE_NETWORK_BLOCKED")
    m = plan.mounts
    if plan.docker_stop_timeout_seconds != DOCKER_STOP_TIMEOUT_SEC:
        raise OneshotError("MD08_C4B_STOP_TIMEOUT_MISMATCH")
    if not isinstance(linked_snapshot_digest, str) or len(linked_snapshot_digest) != 64:
        raise OneshotError("MD08_C4B_SNAPSHOT_DIGEST_INVALID")
    if any(c not in "0123456789abcdef" for c in linked_snapshot_digest):
        raise OneshotError("MD08_C4B_SNAPSHOT_DIGEST_INVALID")
    if allow_synthetic_harness:
        if not synthetic_wall_clock:
            raise OneshotError("MD08_C4B_SYNTHETIC_CLOCK_REQUIRED")
        synth_flag = "yes"
    else:
        if synthetic_wall_clock:
            raise OneshotError("MD08_C4B_SYNTHETIC_MIX_FORBIDDEN")
        synth_flag = "no"
    args = [
        "docker", "run",
        "--name", plan.container_name,
        "--rm",
        "--restart", plan.restart,
        "--user", plan.user,
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true",
        "--network", plan.network_mode,
        "--pids-limit", str(plan.pids_limit),
        "--memory", plan.memory,
        "--cpu-quota", plan.cpu_quota,
        "--stop-timeout", str(plan.docker_stop_timeout_seconds),
        # read-only rootfs still needs a private /tmp for interpreter scratch.
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m,uid=1000,gid=1000,mode=1777",
        "--mount", (
            f"type=bind,src={m.host_kis_shared},dst={m.container_kis_state},"
            "readonly=false,bind-propagation=rprivate"
        ),
        "--mount", (
            f"type=bind,src={m.host_md06_ro},dst={m.container_md06_ro},"
            "readonly=true,bind-propagation=rprivate"
        ),
        "--mount", (
            f"type=bind,src={m.host_md08_progress},dst={m.container_md08_progress},"
            "readonly=false,bind-propagation=rprivate"
        ),
        "--mount", (
            f"type=bind,src={m.host_kis_appkey},dst={m.container_kis_appkey},"
            "readonly=true,bind-propagation=rprivate"
        ),
        "--mount", (
            f"type=bind,src={m.host_kis_appsecret},dst={m.container_kis_appsecret},"
            "readonly=true,bind-propagation=rprivate"
        ),
        "-e", f"FOLIOSENTRY_MD06_STATE_DIR={m.container_kis_state}",
        "-e", f"FOLIOSENTRY_MD06_RO_DIR={m.container_md06_ro}",
        "-e", f"FOLIOSENTRY_MD08_PROGRESS_DIR={m.container_md08_progress}",
        "-e", (
            f"FOLIOSENTRY_MD08_MD06_OBSERVATION_FILE="
            f"{m.container_kis_state}/md06-host-observation.json"
        ),
        "-e", f"FOLIOSENTRY_MD08_PROCESS_HARD_TIMEOUT_SECONDS={int(plan.hard_timeout_seconds)}",
        "-e", f"FOLIOSENTRY_MD08_OWNER_APPROVAL_ID={plan.approval_id}",
        "-e", "FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED=yes",
        "-e", "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED=no",
        "-e", (
            "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED="
            + ("yes" if allow_synthetic_harness else "no")
        ),
        "-e", f"{ENV_LINKED_SNAPSHOT_DIGEST}={linked_snapshot_digest}",
        "-e", f"{ENV_RUN_BUDGET_SECONDS}={plan.run_budget_seconds}",
        "-e", f"FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION={synth_flag}",
    ]
    if host_deadline_monotonic is not None:
        from app.md08_c5c2_host_admission import ENV_HOST_DEADLINE_MONOTONIC

        if allow_synthetic_harness:
            raise OneshotError("MD08_C5C2_SYNTHETIC_HOST_DEADLINE_FORBIDDEN")
        if not math.isfinite(host_deadline_monotonic) or host_deadline_monotonic <= 0:
            raise OneshotError("MD08_C5C2_HOST_DEADLINE_INVALID")
        args.extend(["-e", f"{ENV_HOST_DEADLINE_MONOTONIC}={host_deadline_monotonic}"])
    if synthetic_wall_clock:
        args.extend(["-e", f"FOLIOSENTRY_MD08_C3_SYNTHETIC_WALL_CLOCK={synthetic_wall_clock}"])
    if allow_synthetic_harness:
        # Scratch SQLite is seeded on the host progress mount (never ops DB).
        sqlite_container = f"{m.container_md08_progress}/synthetic.sqlite"
        args.extend([
            "-e", f"FOLIOSENTRY_MD08_C3_SYNTHETIC_SQLITE_PATH={sqlite_container}",
        ])
    for key, value in plan.labels.items():
        args.extend(["--label", f"{key}={value}"])
    args.append(plan.image_digest)
    args.extend(entrypoint_argv(plan, allow_synthetic_harness=allow_synthetic_harness))
    blob = " ".join(args)
    if "docker.sock" in blob:
        raise OneshotError("MD08_C4B_DOCKER_SOCKET_FORBIDDEN")
    # Guard against ENTRYPOINT duplication regressions.
    if "python -m" in blob or ENTRYPOINT_MODULE in blob:
        raise OneshotError("MD08_C4B_ENTRYPOINT_ARGV_DUPLICATE")
    return args


def load_and_bind_linked_snapshot_for_worker(
    *,
    projection_dir: Path,
    kis_shared_dir: Path,
    now: datetime,
    run_budget_seconds: float,
    expected_digest: str | None = None,
) -> LinkedOpsSnapshot:
    """PID1/worker: load once, gate, optionally match host-bound digest.

    Callers must reuse this returned snapshot — do not reload a different one.
    """
    snapshot = load_linked_ops_snapshot(
        projection_dir=projection_dir,
        kis_shared_dir=kis_shared_dir,
        now=now,
    )
    assert_linked_snapshot_allows_worker(
        snapshot, now=now, run_budget_seconds=run_budget_seconds,
    )
    digest = snapshot_digest(snapshot)
    if expected_digest is not None and digest != expected_digest:
        raise OneshotError("MD08_C4B_SNAPSHOT_DIGEST_MISMATCH")
    return snapshot


def assert_launch_identity(plan: OneshotLaunchPlan) -> None:
    """Container/image/run label identity contract before any cleanup argv."""
    if not plan.container_name.startswith(f"{COLLECTOR_CONTAINER_NAME}-"):
        raise OneshotError("MD08_C4B_CONTAINER_NAME_INVALID")
    if plan.labels.get(LABEL_PROJECT) != "oneshot":
        raise OneshotError("MD08_C4B_LABEL_PROJECT_INVALID")
    if plan.labels.get(LABEL_RUN_ID) != plan.run_id:
        raise OneshotError("MD08_C4B_LABEL_RUN_ID_MISMATCH")
    if plan.labels.get(LABEL_IMAGE) != plan.image_digest:
        raise OneshotError("MD08_C4B_LABEL_IMAGE_MISMATCH")
    if plan.labels.get(LABEL_POLICY) != POLICY_VERSION:
        raise OneshotError("MD08_C4B_LABEL_POLICY_MISMATCH")
    if plan.docker_stop_timeout_seconds < int(plan.hard_timeout_seconds) + int(TERM_GRACE_SEC):
        raise OneshotError("MD08_C4B_STOP_TIMEOUT_UNDER_PID1_BUDGET")


def assert_ops_launcher_allowed() -> None:
    if MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED is True:
        raise OneshotError("MD08_C4B_OPS_LAUNCHER_BLOCKED_UNTIL_C4C")
    raise OneshotError("MD08_C4B_OPS_LAUNCHER_CONSTANT_INVALID")


def snapshot_digest(snapshot: LinkedOpsSnapshot) -> str:
    material = b"|".join((
        snapshot.generation.generation_id.encode("utf-8"),
        snapshot.ops_link.projection_generation_id.encode("utf-8"),
        snapshot.observation_written_at.isoformat().encode("utf-8"),
        snapshot.schedule_payload,
        snapshot.last_kr_payload,
        snapshot.last_us_payload,
        hashlib.sha256(snapshot.observation_raw).digest(),
    ))
    return hashlib.sha256(material).hexdigest()


def earliest_md06_pressure_at(snapshot: LinkedOpsSnapshot) -> datetime | None:
    """Parse next_fire_at from the already-validated observation bytes."""
    try:
        data = json.loads(snapshot.observation_raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise OneshotError("MD08_C4B_OBS_INVALID") from exc
    times: list[datetime] = []
    for market in ("KR", "US"):
        block = data.get(market)
        if not isinstance(block, dict):
            raise OneshotError("MD08_C4B_OBS_INVALID")
        raw = block.get("next_fire_at")
        if raw is None:
            continue
        if not isinstance(raw, str):
            raise OneshotError("MD08_C4B_OBS_INVALID")
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise OneshotError("MD08_C4B_OBS_INVALID") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise OneshotError("MD08_C4B_OBS_INVALID")
        times.append(parsed)
    if not times:
        return None
    return min(times)


def assert_backup_allows_launch(backup: BackupGuardSnapshot) -> None:
    if backup_blocks_md08(backup):
        raise OneshotError("MD08_C4B_BACKUP_BLOCKS_LAUNCH")


def load_backup_fixture(path: Path, *, now: datetime) -> BackupGuardSnapshot:
    """Explicit synthetic backup fixture only (no silent KNOWN placeholder)."""
    now_a = _require_aware(now)
    validate_existing_private_file(path, code="MD08_C4B_BACKUP_FIXTURE", max_bytes=4096)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    if len(raw) > 4096:
        raise OneshotError("MD08_C4B_BACKUP_FIXTURE_TOO_LARGE")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise OneshotError("MD08_C4B_BACKUP_FIXTURE_INVALID") from exc
    if not isinstance(data, dict) or data.get("schema") != "MD08C4B_BACKUP_FIXTURE_V1":
        raise OneshotError("MD08_C4B_BACKUP_FIXTURE_INVALID")
    required = (
        "timer_active", "service_active", "unit_file_state", "clarity", "imminent",
    )
    for key in required:
        if key not in data:
            raise OneshotError("MD08_C4B_BACKUP_FIXTURE_INVALID")
    next_raw = data.get("next_fire_at")
    next_fire: datetime | None
    if next_raw is None:
        next_fire = None
    elif isinstance(next_raw, str):
        try:
            next_fire = datetime.fromisoformat(next_raw)
        except ValueError as exc:
            raise OneshotError("MD08_C4B_BACKUP_FIXTURE_INVALID") from exc
        if next_fire.tzinfo is None or next_fire.utcoffset() is None:
            raise OneshotError("MD08_C4B_BACKUP_FIXTURE_INVALID")
    else:
        raise OneshotError("MD08_C4B_BACKUP_FIXTURE_INVALID")
    clarity = data["clarity"]
    if clarity not in ("KNOWN", "UNCLEAR"):
        raise OneshotError("MD08_C4B_BACKUP_FIXTURE_INVALID")
    return BackupGuardSnapshot(
        timer_active=bool(data["timer_active"]),
        service_active=bool(data["service_active"]),
        unit_file_state=str(data["unit_file_state"]),
        next_fire_at=next_fire,
        observed_at=now_a,
        clarity=clarity,  # type: ignore[arg-type]
        imminent=bool(data["imminent"]),
    )


def assert_ops_env_rejects_synthetic_mix(env: Mapping[str, str]) -> None:
    """Real ops launch must never carry synthetic clock/integration flags."""
    synth = str(env.get("FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION", "")).strip().lower()
    clock = str(env.get("FOLIOSENTRY_MD08_C3_SYNTHETIC_WALL_CLOCK", "")).strip()
    if synth == "yes" or clock:
        raise OneshotError("MD08_C4B_SYNTHETIC_MIX_FORBIDDEN")


def common_launcher_lock_path(progress_dir: Path) -> Path:
    validate_existing_private_dir(progress_dir, code="MD08_C4B_PROGRESS")
    return progress_dir / COMMON_LAUNCHER_LOCK_NAME


@contextmanager
def hold_common_launcher_flock(progress_dir: Path) -> Iterator[Path]:
    """Single shared non-blocking flock — released on exit (no residual lock)."""
    path = common_launcher_lock_path(progress_dir)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise OneshotError("MD08_C4B_RUN_LOCK_FAILED") from exc
    try:
        info = os.fstat(fd)
        if not private_mode(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
            raise OneshotError("MD08_C5D_RUN_LOCK_UNSAFE")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OneshotError("MD08_C4B_DUPLICATE_RUN_ACTIVE") from exc
        current = path.lstat()
        if (current.st_dev, current.st_ino, current.st_nlink) != (info.st_dev, info.st_ino, 1):
            raise OneshotError("MD08_C5D_RUN_LOCK_IDENTITY_CHANGED")
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, f"{POLICY_VERSION}\n{os.getpid()}\n".encode("utf-8"))
        os.fsync(fd)
        yield path
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def docker_ps_label_filter_argv(*, run_id: str | None = None) -> list[str]:
    args = ["docker", "ps", "-a", "--filter", f"label={LABEL_PROJECT}=oneshot"]
    if run_id is not None:
        if RUN_ID_RE.fullmatch(run_id) is None:
            raise OneshotError("MD08_C4B_RUN_ID_INVALID")
        args.extend(["--filter", f"label={LABEL_RUN_ID}={run_id}"])
    return args


def docker_stop_rm_argv(plan: OneshotLaunchPlan) -> list[list[str]]:
    """Targeted stop+rm argv only — never touches other compose services."""
    assert_launch_identity(plan)
    return [
        [
            "docker", "stop", "-t", str(int(plan.docker_stop_timeout_seconds)),
            plan.container_name,
        ],
        ["docker", "rm", "-f", plan.container_name],
    ]


def assert_linked_snapshot_allows_worker(
    snapshot: LinkedOpsSnapshot,
    *,
    now: datetime,
    run_budget_seconds: float,
) -> None:
    """Consume the same linked snapshot for worker safety (no second mix)."""
    now_a = _require_aware(now)
    try:
        data = json.loads(snapshot.observation_raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise OneshotError("MD08_C4B_OBS_INVALID") from exc
    if not isinstance(data, dict):
        raise OneshotError("MD08_C4B_OBS_INVALID")
    for market in ("KR", "US"):
        block = data.get(market)
        if not isinstance(block, dict):
            raise OneshotError("MD08_C4B_OBS_INVALID")
        for key in ("timer_active", "service_active"):
            if type(block.get(key)) is not bool:
                raise OneshotError("MD08_C4B_OBS_INVALID")
        clarity = block.get("clarity")
        if clarity != "KNOWN":
            raise OneshotError("MD08_C4B_MD06_UNCLEAR")
        if block.get("service_active") is True:
            raise OneshotError("MD08_C4B_MD06_SERVICE_RUNNING")
        unit = block.get("unit_file_state")
        # Disabled timers are allowed only when next_fire is absent and inactive.
        if unit == "disabled":
            if block.get("timer_active") or block.get("next_fire_at") is not None:
                raise OneshotError("MD08_C4B_MD06_DISABLED_INCONSISTENT")
        elif unit not in {"enabled", "static"}:
            raise OneshotError("MD08_C4B_MD06_UNCLEAR")
        elif (unit == "enabled" or block["timer_active"]) and block.get("next_fire_at") is None:
            raise OneshotError("MD08_C4B_MD06_UNCLEAR")
    try:
        assert_backup_observation_allows(snapshot.observation_raw, now=now_a)
    except ObservationWriterError as exc:
        raise OneshotError(str(exc)) from exc
    try:
        schedule = parse_schedule_bytes(snapshot.schedule_payload)
    except FsContractError as exc:
        raise OneshotError(str(exc)) from exc
    if schedule.get("enabled") is not True:
        raise OneshotError("MD08_C4B_MD06_SCHEDULE_DISABLED")
    age = now_a - snapshot.observation_written_at
    if age < timedelta(0) or age > DEFAULT_OBSERVATION_MAX_AGE:
        raise OneshotError("MD08_C4B_OBS_STALE")
    assert_md06_headroom_allows(
        now=now_a,
        next_pressure_at=earliest_md06_pressure_at(snapshot),
        run_budget_seconds=run_budget_seconds,
    )


def revalidate_pre_launch(
    *,
    mounts: MountPlan,
    now: datetime,
    backup: BackupGuardSnapshot,
    run_budget_seconds: float,
    observation_max_age: timedelta = DEFAULT_OBSERVATION_MAX_AGE,
) -> LinkedOpsSnapshot:
    """Immediate pre-start: paths → same snapshot → backup → MD06 worker gate."""
    validated = validate_mount_plan(mounts)
    assert_backup_allows_launch(backup)
    snapshot = load_linked_ops_snapshot(
        projection_dir=validated.host_md06_ro,
        kis_shared_dir=validated.host_kis_shared,
        now=now,
        observation_max_age=observation_max_age,
    )
    assert_linked_snapshot_allows_worker(
        snapshot, now=now, run_budget_seconds=run_budget_seconds,
    )
    validate_mount_plan(validated)
    return snapshot


__all__ = (
    "COLLECTOR_COMPOSE_SERVICE",
    "COLLECTOR_CONTAINER_NAME",
    "COMMON_LAUNCHER_LOCK_NAME",
    "DEFAULT_OBSERVATION_MAX_AGE",
    "DOCKER_STOP_TIMEOUT_SEC",
    "ENTRYPOINT_MODULE",
    "ENV_LINKED_SNAPSHOT_DIGEST",
    "ENV_RUN_BUDGET_SECONDS",
    "LABEL_IMAGE",
    "LABEL_POLICY",
    "LABEL_PROJECT",
    "LABEL_RUN_ID",
    "MAX_HARD_TIMEOUT_SECONDS",
    "MAX_RUN_BUDGET_SECONDS",
    "MD08C4B_DOCKER_EXEC_COLLECT_WINDOW_STILL_BLOCKED",
    "MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5",
    "MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED",
    "OPS_LINK_FILENAME",
    "POLICY_VERSION",
    "C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD",
    "LinkedOpsSnapshot",
    "MountPlan",
    "OneshotError",
    "OneshotLaunchPlan",
    "assert_backup_allows_launch",
    "assert_launch_identity",
    "assert_linked_snapshot_allows_worker",
    "assert_md06_headroom_allows",
    "assert_ops_env_rejects_synthetic_mix",
    "assert_ops_launcher_allowed",
    "build_oneshot_launch_plan",
    "common_launcher_lock_path",
    "docker_ps_label_filter_argv",
    "docker_run_argv",
    "docker_stop_rm_argv",
    "earliest_md06_pressure_at",
    "entrypoint_argv",
    "estimate_run_budget_seconds",
    "hold_common_launcher_flock",
    "load_and_bind_linked_snapshot_for_worker",
    "load_backup_fixture",
    "load_linked_ops_snapshot",
    "new_run_id",
    "revalidate_pre_launch",
    "snapshot_digest",
    "validate_existing_private_dir",
    "validate_existing_private_file",
    "validate_image_digest",
    "validate_mount_plan",
)
