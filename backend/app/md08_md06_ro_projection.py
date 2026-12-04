"""MD08C4-A: MD06 schedule/last-status RO projection publisher (offline).

Publishes only ``md06-schedule.json`` and ``md06-last-{KR,US}.json`` into a
private projection directory. Never copies secrets, deploy env, or the full
config directory. Atomic temp+fsync+rename. Caller-owned paths only.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import stat
from typing import Iterable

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
MAX_FILE_BYTES = 4096
POLICY_VERSION = "MD08C4A_MD06_RO_PROJECTION_V1"


class Md06RoProjectionError(RuntimeError):
    """Fixed error code only."""


@dataclass(frozen=True, slots=True)
class ProjectionPublishResult:
    projection_dir: Path
    published: tuple[str, ...]
    skipped_missing: tuple[str, ...]
    written_at: datetime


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


def _open_regular_0600(path: Path) -> tuple[int, os.stat_result]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_MISSING") from exc
    try:
        info = os.fstat(fd)
        if stat.S_ISLNK(path.lstat().st_mode):
            os.close(fd)
            raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_SYMLINK")
        if not _private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
            os.close(fd)
            raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_PERMS_INVALID")
        if info.st_size > MAX_FILE_BYTES:
            os.close(fd)
            raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_TOO_LARGE")
        if stat.S_ISFIFO(info.st_mode) or not stat.S_ISREG(info.st_mode):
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
    if data.get("market") not in (None, market):
        # Allow historical files without market key; reject wrong market.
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


def _atomic_write(directory: Path, name: str, raw: bytes) -> None:
    if name not in ALLOWED_NAMES:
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
    if stat.S_ISLNK(info.st_mode) or not _private(info, stat.S_ISDIR, 0o700):
        # Parent may be 0700 state root; if wider, refuse.
        if not (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()):
            raise Md06RoProjectionError("MD08_C4A_PROJECTION_PARENT_UNSAFE")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise Md06RoProjectionError("MD08_C4A_PROJECTION_PARENT_UNSAFE")
    os.mkdir(directory, 0o700)
    return validate_projection_directory(directory)


def publish_md06_ro_projection(
    *,
    source_config_dir: Path,
    projection_dir: Path,
    lock_root: Path | None = None,
    require_schedule: bool = True,
    names: Iterable[str] | None = None,
    now: datetime | None = None,
) -> ProjectionPublishResult:
    """Copy allowed MD06 JSON files into the RO projection directory."""
    source = validate_source_config_directory(source_config_dir)
    dest = ensure_projection_directory(projection_dir)
    if lock_root is not None:
        try:
            assert_split_roots(lock_root, dest)
        except PathContractError as exc:
            raise Md06RoProjectionError(str(exc)) from exc

    wanted = tuple(names) if names is not None else tuple(sorted(ALLOWED_NAMES))
    for name in wanted:
        if name not in ALLOWED_NAMES:
            raise Md06RoProjectionError("MD08_C4A_FORBIDDEN_NAME")

    published: list[str] = []
    skipped: list[str] = []
    for name in wanted:
        src = source / name
        try:
            link_info = src.lstat()
        except OSError:
            if name == "md06-schedule.json" and require_schedule:
                raise Md06RoProjectionError("MD08_C4A_SCHEDULE_MISSING")
            skipped.append(name)
            continue
        if stat.S_ISLNK(link_info.st_mode):
            raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_SYMLINK")
        if not stat.S_ISREG(link_info.st_mode):
            raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_NOT_REGULAR")
        raw = _read_validated(src, name=name)
        _atomic_write(dest, name, raw)
        published.append(name)

    # Remove stale projection files that are no longer present in source.
    for name in ALLOWED_NAMES:
        if name in published or name in skipped:
            continue
        stale = dest / name
        if stale.exists() and name not in wanted:
            continue
        if name in skipped and stale.exists():
            try:
                os.unlink(stale)
            except OSError as exc:
                raise Md06RoProjectionError("MD08_C4A_STALE_REMOVE_FAILED") from exc

    written = now if now is not None else datetime.now(timezone.utc)
    if written.tzinfo is None or written.utcoffset() is None:
        raise Md06RoProjectionError("MD08_C4A_INVALID_CLOCK")
    return ProjectionPublishResult(
        projection_dir=dest,
        published=tuple(published),
        skipped_missing=tuple(skipped),
        written_at=written,
    )


def list_projection_filenames(directory: Path) -> tuple[str, ...]:
    dest = validate_projection_directory(directory)
    names: list[str] = []
    for entry in sorted(dest.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.name not in ALLOWED_NAMES:
            raise Md06RoProjectionError("MD08_C4A_FOREIGN_FILE")
        names.append(entry.name)
    return tuple(names)


__all__ = (
    "ALLOWED_NAMES",
    "MAX_FILE_BYTES",
    "POLICY_VERSION",
    "Md06RoProjectionError",
    "ProjectionPublishResult",
    "ensure_projection_directory",
    "list_projection_filenames",
    "publish_md06_ro_projection",
    "validate_projection_directory",
    "validate_source_config_directory",
)
