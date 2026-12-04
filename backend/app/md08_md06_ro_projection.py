"""MD08C4-A: MD06 schedule/last-status RO projection publisher (offline).

Publishes a full 3-file generation (schedule + last-KR/US) into a private
projection directory. Never copies secrets or mutates MD06 source files.
Fail closed on partial/missing/permission errors; never mix generations.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
from typing import Mapping

from app.md08_md06_observation import (
    SCHEDULE_KEYS,
    Md06ObservationError,
    validate_shared_state_directory,
)
from app.md08_path_contracts import PathContractError, assert_split_roots

ALLOWED_NAMES = frozenset({
    "md06-schedule.json",
    "md06-last-KR.json",
    "md06-last-US.json",
})
REQUIRED_NAMES = tuple(sorted(ALLOWED_NAMES))
GENERATION_NAME = "md06-ro-generation.json"
GENERATION_SCHEMA = "MD08C4A_RO_GENERATION_V1"
MAX_FILE_BYTES = 4096
MAX_GENERATION_AGE = timedelta(hours=36)
POLICY_VERSION = "MD08C4A_MD06_RO_PROJECTION_V2"


class Md06RoProjectionError(RuntimeError):
    """Fixed error code only."""


@dataclass(frozen=True, slots=True)
class ProjectionPublishResult:
    projection_dir: Path
    published: tuple[str, ...]
    skipped_missing: tuple[str, ...]
    written_at: datetime
    generation_id: str
    file_digests: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class ProjectionGeneration:
    generation_id: str
    written_at: datetime
    file_digests: Mapping[str, str]
    fresh: bool


def _private(info: os.stat_result, kind, mode: int) -> bool:
    return (
        kind(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == mode
    )


def validate_projection_directory(directory: Path) -> Path:
    try:
        return validate_shared_state_directory(directory)
    except Md06ObservationError as exc:
        raise Md06RoProjectionError(str(exc)) from exc


def validate_source_config_directory(directory: Path) -> Path:
    if not isinstance(directory, Path) or not directory.is_absolute():
        raise Md06RoProjectionError("MD08_C4A_SOURCE_PATH_INVALID")
    try:
        info = directory.lstat()
    except OSError as exc:
        raise Md06RoProjectionError("MD08_C4A_SOURCE_PATH_MISSING") from exc
    if stat.S_ISLNK(info.st_mode):
        raise Md06RoProjectionError("MD08_C4A_SOURCE_PATH_SYMLINK")
    if not _private(info, stat.S_ISDIR, 0o700):
        raise Md06RoProjectionError("MD08_C4A_SOURCE_PERMS_INVALID")
    return directory


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _open_regular_0600(path: Path) -> tuple[int, os.stat_result]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_MISSING") from exc
    try:
        info = os.fstat(fd)
        if not _private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
            os.close(fd)
            raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_PERMS_INVALID")
        if info.st_size > MAX_FILE_BYTES:
            os.close(fd)
            raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_TOO_LARGE")
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_NOT_REGULAR")
        return fd, info
    except Md06RoProjectionError:
        raise
    except Exception:
        os.close(fd)
        raise


def _validate_schedule_bytes(raw: bytes) -> None:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise Md06RoProjectionError("MD08_C4A_SCHEDULE_INVALID") from exc
    if not isinstance(data, dict) or set(data.keys()) != SCHEDULE_KEYS:
        raise Md06RoProjectionError("MD08_C4A_SCHEDULE_INVALID")
    if type(data["enabled"]) is not bool or type(data["allow_new_token"]) is not bool:
        raise Md06RoProjectionError("MD08_C4A_SCHEDULE_INVALID")
    if not isinstance(data["backend_image"], str) or not data["backend_image"]:
        raise Md06RoProjectionError("MD08_C4A_SCHEDULE_INVALID")


def _validate_last_status_bytes(raw: bytes, *, market: str) -> None:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise Md06RoProjectionError("MD08_C4A_STATUS_INVALID") from exc
    if not isinstance(data, dict):
        raise Md06RoProjectionError("MD08_C4A_STATUS_INVALID")
    if "market" in data and data.get("market") != market:
        raise Md06RoProjectionError("MD08_C4A_STATUS_INVALID")
    recorded = data.get("recorded_at")
    status = data.get("status")
    if not isinstance(recorded, str) or not isinstance(status, str) or not status:
        raise Md06RoProjectionError("MD08_C4A_STATUS_INVALID")
    try:
        parsed = datetime.fromisoformat(recorded)
    except ValueError as exc:
        raise Md06RoProjectionError("MD08_C4A_STATUS_INVALID") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise Md06RoProjectionError("MD08_C4A_STATUS_INVALID")


def _read_validated(path: Path, *, name: str) -> bytes:
    try:
        link_info = path.lstat()
    except OSError as exc:
        raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_MISSING") from exc
    if stat.S_ISLNK(link_info.st_mode):
        raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_SYMLINK")
    if not stat.S_ISREG(link_info.st_mode):
        raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_NOT_REGULAR")
    fd, _info = _open_regular_0600(path)
    try:
        raw = os.read(fd, MAX_FILE_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_FILE_BYTES:
        raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_TOO_LARGE")
    if name == "md06-schedule.json":
        _validate_schedule_bytes(raw)
    elif name == "md06-last-KR.json":
        _validate_last_status_bytes(raw, market="KR")
    elif name == "md06-last-US.json":
        _validate_last_status_bytes(raw, market="US")
    else:
        raise Md06RoProjectionError("MD08_C4A_FORBIDDEN_NAME")
    return raw


def _atomic_write_bytes(directory: Path, name: str, raw: bytes) -> None:
    if name not in ALLOWED_NAMES and name != GENERATION_NAME:
        raise Md06RoProjectionError("MD08_C4A_FORBIDDEN_NAME")
    target = directory / name
    tmp = directory / f".{name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    fd = os.open(
        tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
        os.chmod(target, 0o600)
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def ensure_projection_directory(directory: Path) -> Path:
    if not isinstance(directory, Path) or not directory.is_absolute():
        raise Md06RoProjectionError("MD08_C4A_PROJECTION_PATH_INVALID")
    if directory.exists():
        return validate_projection_directory(directory)
    try:
        parent = directory.parent
        info = parent.lstat()
    except OSError as exc:
        raise Md06RoProjectionError("MD08_C4A_PROJECTION_PARENT_MISSING") from exc
    if not (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()):
        raise Md06RoProjectionError("MD08_C4A_PROJECTION_PARENT_UNSAFE")
    if stat.S_ISLNK(info.st_mode) or (stat.S_IMODE(info.st_mode) & 0o077):
        raise Md06RoProjectionError("MD08_C4A_PROJECTION_PARENT_UNSAFE")
    os.mkdir(directory, 0o700)
    return validate_projection_directory(directory)


def _invalidate_generation(directory: Path) -> None:
    """Remove generation marker so stale/partial projections cannot pass as fresh."""
    path = directory / GENERATION_NAME
    try:
        if path.exists() or path.is_symlink():
            os.unlink(path)
    except OSError as exc:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_INVALIDATE_FAILED") from exc


def _load_source_generation(source: Path) -> dict[str, bytes]:
    """Read+validate all required source files before any projection write."""
    payloads: dict[str, bytes] = {}
    for name in REQUIRED_NAMES:
        payloads[name] = _read_validated(source / name, name=name)
    # Re-read once and require byte-identical content (detect mid-publish source change).
    for name in REQUIRED_NAMES:
        again = _read_validated(source / name, name=name)
        if again != payloads[name]:
            raise Md06RoProjectionError("MD08_C4A_SOURCE_CHANGED_DURING_READ")
    return payloads


def publish_md06_ro_projection(
    *,
    source_config_dir: Path,
    projection_dir: Path,
    lock_root: Path | None = None,
    require_schedule: bool = True,
    now: datetime | None = None,
) -> ProjectionPublishResult:
    """Publish one complete RO generation. Never mutates source files."""
    _ = require_schedule  # complete generation always requires schedule + both last-status
    source = validate_source_config_directory(source_config_dir)
    dest = ensure_projection_directory(projection_dir)
    if lock_root is not None:
        try:
            assert_split_roots(lock_root, dest)
        except PathContractError as exc:
            raise Md06RoProjectionError(str(exc)) from exc

    written = now if now is not None else datetime.now(timezone.utc)
    if written.tzinfo is None or written.utcoffset() is None:
        raise Md06RoProjectionError("MD08_C4A_INVALID_CLOCK")

    try:
        payloads = _load_source_generation(source)
    except Md06RoProjectionError:
        # Fail closed: do not leave a usable mixed generation.
        _invalidate_generation(dest)
        raise

    digests = {name: _digest(raw) for name, raw in payloads.items()}
    generation_id = secrets.token_hex(16)
    # Write payload files first, generation marker last (readers require marker).
    try:
        for name in REQUIRED_NAMES:
            _atomic_write_bytes(dest, name, payloads[name])
        # Remove unexpected files (never leave foreign/partial names).
        for entry in dest.iterdir():
            if entry.name.startswith("."):
                continue
            if entry.name in ALLOWED_NAMES or entry.name == GENERATION_NAME:
                continue
            try:
                os.unlink(entry)
            except IsADirectoryError as exc:
                raise Md06RoProjectionError("MD08_C4A_FOREIGN_FILE") from exc
            except OSError as exc:
                raise Md06RoProjectionError("MD08_C4A_STALE_REMOVE_FAILED") from exc
        manifest = {
            "schema": GENERATION_SCHEMA,
            "policy_version": POLICY_VERSION,
            "generation_id": generation_id,
            "written_at": written.isoformat(),
            "files": digests,
        }
        raw_manifest = json.dumps(
            manifest, separators=(",", ":"), sort_keys=True,
        ).encode("utf-8")
        _atomic_write_bytes(dest, GENERATION_NAME, raw_manifest)
    except Exception:
        _invalidate_generation(dest)
        raise

    return ProjectionPublishResult(
        projection_dir=dest,
        published=REQUIRED_NAMES,
        skipped_missing=(),
        written_at=written,
        generation_id=generation_id,
        file_digests=digests,
    )


def read_projection_generation(
    directory: Path,
    *,
    now: datetime,
    max_age: timedelta = MAX_GENERATION_AGE,
) -> ProjectionGeneration:
    """Validate complete generation; mismatch/stale/partial → error."""
    dest = validate_projection_directory(directory)
    if now.tzinfo is None or now.utcoffset() is None:
        raise Md06RoProjectionError("MD08_C4A_INVALID_CLOCK")
    path = dest / GENERATION_NAME
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_MISSING") from exc
    try:
        info = os.fstat(fd)
        if not _private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
            raise Md06RoProjectionError("MD08_C4A_GENERATION_PERMS_INVALID")
        raw = os.read(fd, MAX_FILE_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_FILE_BYTES:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_TOO_LARGE")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_INVALID") from exc
    if not isinstance(data, dict) or data.get("schema") != GENERATION_SCHEMA:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_INVALID")
    gid = data.get("generation_id")
    written_raw = data.get("written_at")
    files = data.get("files")
    if not isinstance(gid, str) or not gid:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_INVALID")
    if not isinstance(written_raw, str) or not isinstance(files, dict):
        raise Md06RoProjectionError("MD08_C4A_GENERATION_INVALID")
    if set(files.keys()) != ALLOWED_NAMES:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_INCOMPLETE")
    try:
        written = datetime.fromisoformat(written_raw)
    except ValueError as exc:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_INVALID") from exc
    if written.tzinfo is None or written.utcoffset() is None:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_INVALID")
    age = now - written
    fresh = timedelta(0) <= age <= max_age
    if not fresh:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_STALE")
    digests: dict[str, str] = {}
    for name in REQUIRED_NAMES:
        expected = files.get(name)
        if not isinstance(expected, str) or len(expected) != 64:
            raise Md06RoProjectionError("MD08_C4A_GENERATION_INVALID")
        raw_file = _read_validated(dest / name, name=name)
        actual = _digest(raw_file)
        if actual != expected:
            raise Md06RoProjectionError("MD08_C4A_GENERATION_DIGEST_MISMATCH")
        digests[name] = actual
    return ProjectionGeneration(
        generation_id=gid,
        written_at=written,
        file_digests=digests,
        fresh=True,
    )


def list_projection_filenames(directory: Path) -> tuple[str, ...]:
    dest = validate_projection_directory(directory)
    names: list[str] = []
    for entry in sorted(dest.iterdir()):
        if entry.name.startswith(".") or entry.name == GENERATION_NAME:
            continue
        if entry.name not in ALLOWED_NAMES:
            raise Md06RoProjectionError("MD08_C4A_FOREIGN_FILE")
        names.append(entry.name)
    return tuple(names)


def invalidate_projection_generation(directory: Path) -> None:
    """Public fail-closed helper for linked observation refresh failures."""
    if directory.exists():
        validate_projection_directory(directory)
        _invalidate_generation(directory)


__all__ = (
    "ALLOWED_NAMES",
    "GENERATION_NAME",
    "GENERATION_SCHEMA",
    "MAX_FILE_BYTES",
    "MAX_GENERATION_AGE",
    "POLICY_VERSION",
    "REQUIRED_NAMES",
    "Md06RoProjectionError",
    "ProjectionGeneration",
    "ProjectionPublishResult",
    "ensure_projection_directory",
    "invalidate_projection_generation",
    "list_projection_filenames",
    "publish_md06_ro_projection",
    "read_projection_generation",
    "validate_projection_directory",
    "validate_source_config_directory",
)
