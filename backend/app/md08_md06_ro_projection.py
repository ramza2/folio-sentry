"""MD08C4-A: MD06 schedule/last-status RO projection publisher (stdlib-only).

Publishes a full 3-file generation (schedule + last-KR/US) into a private
projection directory. Never copies secrets or mutates MD06 source files.
Foreign files → fail closed (never auto-delete). Never mix generations.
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

from app.md08_md06_fs_contract import (
    MAX_JSON_BYTES,
    FsContractError,
    assert_ops_path_separation,
    parse_last_status_bytes,
    parse_schedule_bytes,
    private_mode,
    validate_private_dir_0700,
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
MAX_FILE_BYTES = MAX_JSON_BYTES
MAX_GENERATION_AGE = timedelta(hours=36)
POLICY_VERSION = "MD08C4A_MD06_RO_PROJECTION_V3"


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
    payloads: Mapping[str, bytes]


def validate_projection_directory(directory: Path) -> Path:
    try:
        return validate_private_dir_0700(directory, code_prefix="MD08_C3_STATE")
    except FsContractError as exc:
        raise Md06RoProjectionError(str(exc)) from exc


def validate_source_config_directory(directory: Path) -> Path:
    try:
        return validate_private_dir_0700(directory, code_prefix="MD08_C4A_SOURCE")
    except FsContractError as exc:
        # Preserve prior codes where tests expect them.
        code = str(exc)
        if code.endswith("_PATH_MISSING"):
            raise Md06RoProjectionError("MD08_C4A_SOURCE_PATH_MISSING") from exc
        if code.endswith("_PATH_SYMLINK"):
            raise Md06RoProjectionError("MD08_C4A_SOURCE_PATH_SYMLINK") from exc
        if code.endswith("_PERMS_INVALID"):
            raise Md06RoProjectionError("MD08_C4A_SOURCE_PERMS_INVALID") from exc
        if code.endswith("_PATH_NOT_ABSOLUTE") or code.endswith("_PATH_INVALID"):
            raise Md06RoProjectionError("MD08_C4A_SOURCE_PATH_INVALID") from exc
        raise Md06RoProjectionError(code) from exc


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _open_regular_0600(path: Path) -> tuple[int, os.stat_result]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Md06RoProjectionError("MD08_C4A_SOURCE_FILE_MISSING") from exc
    try:
        info = os.fstat(fd)
        if not private_mode(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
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
    try:
        if name == "md06-schedule.json":
            parse_schedule_bytes(raw)
        elif name == "md06-last-KR.json":
            parse_last_status_bytes(raw, market="KR")
        elif name == "md06-last-US.json":
            parse_last_status_bytes(raw, market="US")
        else:
            raise Md06RoProjectionError("MD08_C4A_FORBIDDEN_NAME")
    except FsContractError as exc:
        raise Md06RoProjectionError(str(exc)) from exc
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
    path = directory / GENERATION_NAME
    try:
        if path.exists() or path.is_symlink():
            os.unlink(path)
    except OSError as exc:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_INVALIDATE_FAILED") from exc


def _reject_foreign_files(directory: Path) -> None:
    """Fail closed on unexpected names — never auto-delete."""
    for entry in directory.iterdir():
        if entry.name.startswith("."):
            continue
        if entry.name in ALLOWED_NAMES or entry.name == GENERATION_NAME:
            continue
        raise Md06RoProjectionError("MD08_C4A_FOREIGN_FILE")


def _load_source_generation(source: Path) -> dict[str, bytes]:
    payloads: dict[str, bytes] = {}
    for name in REQUIRED_NAMES:
        payloads[name] = _read_validated(source / name, name=name)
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
    _ = require_schedule
    source = validate_source_config_directory(source_config_dir)
    # Path identity/separation MUST precede mkdir, invalidation, or writes so a
    # mis-pointed projection_dir cannot create or clear files.
    if not isinstance(projection_dir, Path) or not projection_dir.is_absolute():
        raise Md06RoProjectionError("MD08_C4A_PROJECTION_PATH_INVALID")
    try:
        assert_ops_path_separation(
            source_config_dir=source,
            projection_dir=projection_dir,
            lock_root=lock_root,
        )
    except FsContractError as exc:
        raise Md06RoProjectionError(str(exc)) from exc
    if lock_root is not None:
        try:
            # Compare against intended projection path before ensure/mkdir.
            assert_split_roots(lock_root, projection_dir)
        except PathContractError as exc:
            raise Md06RoProjectionError(str(exc)) from exc
    dest = ensure_projection_directory(projection_dir)
    # Re-check after ensure in case of race/alias.
    try:
        assert_ops_path_separation(
            source_config_dir=source,
            projection_dir=dest,
            lock_root=lock_root,
        )
    except FsContractError as exc:
        raise Md06RoProjectionError(str(exc)) from exc

    written = now if now is not None else datetime.now(timezone.utc)
    if written.tzinfo is None or written.utcoffset() is None:
        raise Md06RoProjectionError("MD08_C4A_INVALID_CLOCK")

    try:
        _reject_foreign_files(dest)
        payloads = _load_source_generation(source)
    except Md06RoProjectionError:
        _invalidate_generation(dest)
        raise

    digests = {name: _digest(raw) for name, raw in payloads.items()}
    generation_id = secrets.token_hex(16)
    try:
        _reject_foreign_files(dest)
        for name in REQUIRED_NAMES:
            _atomic_write_bytes(dest, name, payloads[name])
        _reject_foreign_files(dest)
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
    """Validate complete generation and return the same-read payloads."""
    dest = validate_projection_directory(directory)
    if now.tzinfo is None or now.utcoffset() is None:
        raise Md06RoProjectionError("MD08_C4A_INVALID_CLOCK")
    _reject_foreign_files(dest)
    path = dest / GENERATION_NAME
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Md06RoProjectionError("MD08_C4A_GENERATION_MISSING") from exc
    try:
        info = os.fstat(fd)
        if not private_mode(info, stat.S_ISREG, 0o600) or info.st_nlink != 1:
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
    if not (timedelta(0) <= age <= max_age):
        raise Md06RoProjectionError("MD08_C4A_GENERATION_STALE")
    digests: dict[str, str] = {}
    payloads: dict[str, bytes] = {}
    for name in REQUIRED_NAMES:
        expected = files.get(name)
        if not isinstance(expected, str) or len(expected) != 64:
            raise Md06RoProjectionError("MD08_C4A_GENERATION_INVALID")
        raw_file = _read_validated(dest / name, name=name)
        actual = _digest(raw_file)
        if actual != expected:
            raise Md06RoProjectionError("MD08_C4A_GENERATION_DIGEST_MISMATCH")
        digests[name] = actual
        payloads[name] = raw_file
    return ProjectionGeneration(
        generation_id=gid,
        written_at=written,
        file_digests=digests,
        fresh=True,
        payloads=payloads,
    )


def list_projection_filenames(directory: Path) -> tuple[str, ...]:
    dest = validate_projection_directory(directory)
    _reject_foreign_files(dest)
    names: list[str] = []
    for entry in sorted(dest.iterdir()):
        if entry.name.startswith(".") or entry.name == GENERATION_NAME:
            continue
        names.append(entry.name)
    return tuple(names)


def invalidate_projection_generation(directory: Path) -> None:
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
