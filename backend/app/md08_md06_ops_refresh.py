"""MD08C4-A: linked RO projection + observation refresh (fail closed).

Ensures a failed/partial projection cannot leave a prior KNOWN observation
that would authorize MD08 collection. Stdlib-only path via projection +
writer + fs_contract (no SQLAlchemy).

Writes ``md06-ops-link.json`` tying projection generation_id to observation
``written_at`` so providers reject stale/mismatched pairs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import stat
from app.md08_md06_fs_contract import (
    FsContractError,
    assert_ops_path_separation,
    private_mode,
    validate_private_dir_0700,
)
from app.md08_md06_observation_writer import (
    HOST_OBSERVATION_FILENAME,
    ObservationWriterError,
    ObservationWriteResult,
    SystemctlShowFn,
    invalidate_observation_file,
    write_observation_from_systemctl,
)
from app.md08_md06_ro_projection import (
    Md06RoProjectionError,
    ProjectionPublishResult,
    invalidate_projection_generation,
    publish_md06_ro_projection,
    validate_source_config_directory,
)

POLICY_VERSION = "MD08C4A_OPS_REFRESH_V2"
OPS_LINK_FILENAME = "md06-ops-link.json"
OPS_LINK_SCHEMA = "MD08C4A_OPS_LINK_V1"
MAX_LINK_BYTES = 4096


class OpsRefreshError(RuntimeError):
    """Fixed error code only."""


@dataclass(frozen=True, slots=True)
class OpsLink:
    projection_generation_id: str
    observation_written_at: datetime
    written_at: datetime


@dataclass(frozen=True, slots=True)
class OpsRefreshResult:
    projection: ProjectionPublishResult
    observation: ObservationWriteResult
    link: OpsLink


def _ops_link_path(kis_shared_dir: Path) -> Path:
    return Path(kis_shared_dir) / OPS_LINK_FILENAME


def invalidate_ops_link(kis_shared_dir: Path) -> None:
    path = _ops_link_path(kis_shared_dir)
    try:
        if path.exists() or path.is_symlink():
            os.unlink(path)
    except OSError as exc:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_INVALIDATE_FAILED") from exc


def write_ops_link(
    kis_shared_dir: Path,
    *,
    projection_generation_id: str,
    observation_written_at: datetime,
    now: datetime,
) -> OpsLink:
    if not isinstance(projection_generation_id, str) or not projection_generation_id:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_INVALID")
    if (
        observation_written_at.tzinfo is None
        or observation_written_at.utcoffset() is None
        or now.tzinfo is None
        or now.utcoffset() is None
    ):
        raise OpsRefreshError("MD08_C4A_INVALID_CLOCK")
    directory = Path(kis_shared_dir)
    try:
        info = directory.lstat()
    except OSError as exc:
        raise OpsRefreshError("MD08_C3_STATE_PATH_MISSING") from exc
    if stat.S_ISLNK(info.st_mode) or not private_mode(info, stat.S_ISDIR, 0o700):
        raise OpsRefreshError("MD08_C3_STATE_PERMS_INVALID")
    payload = {
        "schema": OPS_LINK_SCHEMA,
        "policy_version": POLICY_VERSION,
        "projection_generation_id": projection_generation_id,
        "observation_written_at": observation_written_at.isoformat(),
        "written_at": now.isoformat(),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(raw) > MAX_LINK_BYTES:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_TOO_LARGE")
    path = _ops_link_path(directory)
    tmp = directory / f".{OPS_LINK_FILENAME}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    fd = os.open(
        tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise OpsRefreshError("MD08_C4A_OPS_LINK_WRITE_FAILED") from exc
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return OpsLink(
        projection_generation_id=projection_generation_id,
        observation_written_at=observation_written_at,
        written_at=now,
    )


def read_ops_link(kis_shared_dir: Path) -> OpsLink:
    return read_ops_link_source(kis_shared_dir)[0]


def ops_link_identity(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_ops_link_source(kis_shared_dir: Path) -> tuple[OpsLink, bytes]:
    """Validated stable source bytes; preserve the existing reader API."""
    link,raw,_ = read_ops_link_snapshot(kis_shared_dir)
    return link,raw


def read_ops_link_snapshot(kis_shared_dir: Path) -> tuple[OpsLink, bytes, tuple]:
    """Exact byte and physical identity snapshot of the same opened source."""
    path = _ops_link_path(Path(kis_shared_dir))
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_MISSING") from exc
    try:
        info = os.fstat(fd)
        if not private_mode(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
            raise OpsRefreshError("MD08_C4A_OPS_LINK_PERMS_INVALID")
        raw = os.read(fd, MAX_LINK_BYTES + 1)
        signature=ops_link_identity(info)
        if (len(raw) != info.st_size or signature != ops_link_identity(os.fstat(fd))
                or signature != ops_link_identity(path.lstat())):
            raise OpsRefreshError("MD08_C4A_OPS_LINK_RACE")
    except OSError as exc:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_INVALID") from exc
    finally:
        os.close(fd)
    return parse_ops_link(raw), raw, signature


def verify_ops_link_identity(kis_shared_dir: Path, expected: tuple) -> None:
    path=_ops_link_path(Path(kis_shared_dir))
    try:
        if path.resolve(strict=True)!=path or ops_link_identity(path.lstat())!=expected:
            raise OpsRefreshError("MD08_C4A_OPS_LINK_RACE")
    except OSError as exc:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_RACE") from exc


def parse_ops_link(raw: bytes) -> OpsLink:
    """Exact existing on-disk link validation, reusable on archived bytes.

    File ownership is validated by the caller (live reader or independent
    archived-source pin); this helper performs no filesystem operations.
    """
    if len(raw) > MAX_LINK_BYTES:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_TOO_LARGE")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_INVALID") from exc
    if not isinstance(data, dict) or data.get("schema") != OPS_LINK_SCHEMA:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_INVALID")
    gid = data.get("projection_generation_id")
    obs_raw = data.get("observation_written_at")
    written_raw = data.get("written_at")
    if not isinstance(gid, str) or not gid:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_INVALID")
    if not isinstance(obs_raw, str) or not isinstance(written_raw, str):
        raise OpsRefreshError("MD08_C4A_OPS_LINK_INVALID")
    try:
        obs_at = datetime.fromisoformat(obs_raw)
        written_at = datetime.fromisoformat(written_raw)
    except ValueError as exc:
        raise OpsRefreshError("MD08_C4A_OPS_LINK_INVALID") from exc
    if (
        obs_at.tzinfo is None
        or obs_at.utcoffset() is None
        or written_at.tzinfo is None
        or written_at.utcoffset() is None
    ):
        raise OpsRefreshError("MD08_C4A_OPS_LINK_INVALID")
    return OpsLink(
        projection_generation_id=gid,
        observation_written_at=obs_at,
        written_at=written_at,
    )


def _fail_closed_invalidate(projection_dir: Path, kis_shared_dir: Path) -> None:
    """Best-effort invalidate; escalate if cleanup itself fails."""
    errors: list[str] = []
    try:
        invalidate_projection_generation(projection_dir)
    except (Md06RoProjectionError, OSError) as exc:
        errors.append(str(exc) or "PROJECTION_INVALIDATE_FAILED")
    try:
        invalidate_observation_file(kis_shared_dir)
    except (ObservationWriterError, OSError) as exc:
        errors.append(str(exc) or "OBS_INVALIDATE_FAILED")
    try:
        invalidate_ops_link(kis_shared_dir)
    except (OpsRefreshError, OSError) as exc:
        errors.append(str(exc) or "OPS_LINK_INVALIDATE_FAILED")
    if errors:
        raise OpsRefreshError("MD08_C4A_OPS_REFRESH_CLEANUP_FAILED")


def refresh_projection_and_observation(
    *,
    source_config_dir: Path,
    projection_dir: Path,
    kis_shared_dir: Path,
    lock_root: Path | None = None,
    show: SystemctlShowFn | None = None,
    now: datetime | None = None,
    validate_fire: bool = True,
) -> OpsRefreshResult:
    """Publish complete RO generation then write observation + ops link."""
    clock = now if now is not None else datetime.now(timezone.utc)
    projection: ProjectionPublishResult | None = None
    observation: ObservationWriteResult | None = None
    # Path contracts BEFORE any invalidate/mkdir/cleanup so a wrong path cannot
    # mutate existing files (C4-B residual boundary).
    try:
        validate_source_config_directory(source_config_dir)
        validate_private_dir_0700(Path(kis_shared_dir), code_prefix="MD08_C3_STATE")
        if not isinstance(projection_dir, Path) or not projection_dir.is_absolute():
            raise OpsRefreshError("MD08_C4A_PROJECTION_PATH_INVALID")
        lock = lock_root if lock_root is not None else Path(kis_shared_dir)
        assert_ops_path_separation(
            source_config_dir=Path(source_config_dir),
            projection_dir=Path(projection_dir),
            lock_root=Path(lock),
        )
    except (Md06RoProjectionError, FsContractError) as exc:
        raise OpsRefreshError(str(exc)) from exc
    try:
        # Drop prior link only after path validation succeeds.
        invalidate_ops_link(kis_shared_dir)
        projection = publish_md06_ro_projection(
            source_config_dir=source_config_dir,
            projection_dir=projection_dir,
            lock_root=lock_root if lock_root is not None else kis_shared_dir,
            now=clock,
        )
        observation = write_observation_from_systemctl(
            kis_shared_dir,
            show=show,
            now=clock,
            validate_fire=validate_fire,
        )
        link = write_ops_link(
            kis_shared_dir,
            projection_generation_id=projection.generation_id,
            observation_written_at=observation.written_at,
            now=clock,
        )
    except (
        Md06RoProjectionError,
        ObservationWriterError,
        OpsRefreshError,
        FsContractError,
        OSError,
    ) as exc:
        try:
            _fail_closed_invalidate(projection_dir, kis_shared_dir)
        except OpsRefreshError as cleanup_exc:
            raise OpsRefreshError(str(cleanup_exc)) from exc
        code = str(exc) if str(exc) else "MD08_C4A_OPS_REFRESH_FAILED"
        raise OpsRefreshError(code) from exc

    if projection is None or observation is None:
        _fail_closed_invalidate(projection_dir, kis_shared_dir)
        raise OpsRefreshError("MD08_C4A_OPS_REFRESH_FAILED")

    # Backup-blocked observation remains UNCLEAR (fail closed for collection)
    # but generation+link stay consistent for schedule freshness.
    return OpsRefreshResult(
        projection=projection,
        observation=observation,
        link=link,
    )


__all__ = (
    "OPS_LINK_FILENAME",
    "OPS_LINK_SCHEMA",
    "POLICY_VERSION",
    "OpsLink",
    "OpsRefreshError",
    "OpsRefreshResult",
    "invalidate_ops_link",
    "read_ops_link",
    "refresh_projection_and_observation",
    "write_ops_link",
)
