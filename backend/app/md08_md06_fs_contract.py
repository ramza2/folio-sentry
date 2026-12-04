"""MD08C4-A: stdlib-only MD06 filesystem contracts (no SQLAlchemy).

Shared by host projection/linked-refresh scripts and in-process provider paths.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import stat
from typing import Mapping

SCHEDULE_KEYS = frozenset({"enabled", "allow_new_token", "backend_image"})
MAX_JSON_BYTES = 4096


class FsContractError(RuntimeError):
    """Fixed error code only."""


def private_mode(info: os.stat_result, kind, mode: int) -> bool:
    return (
        kind(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == mode
    )


def validate_private_dir_0700(directory: Path, *, code_prefix: str = "MD08_C3_STATE") -> Path:
    if not isinstance(directory, Path):
        raise FsContractError(f"{code_prefix}_PATH_INVALID")
    if not directory.is_absolute():
        raise FsContractError(f"{code_prefix}_PATH_NOT_ABSOLUTE")
    try:
        info = directory.lstat()
    except OSError as exc:
        raise FsContractError(f"{code_prefix}_PATH_MISSING") from exc
    if stat.S_ISLNK(info.st_mode):
        raise FsContractError(f"{code_prefix}_PATH_SYMLINK")
    if not private_mode(info, stat.S_ISDIR, 0o700):
        raise FsContractError(f"{code_prefix}_PERMS_INVALID")
    return directory


def parse_schedule_bytes(raw: bytes) -> dict[str, object]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise FsContractError("MD08_C4A_SCHEDULE_INVALID") from exc
    if not isinstance(data, dict) or set(data.keys()) != SCHEDULE_KEYS:
        raise FsContractError("MD08_C4A_SCHEDULE_INVALID")
    if type(data["enabled"]) is not bool or type(data["allow_new_token"]) is not bool:
        raise FsContractError("MD08_C4A_SCHEDULE_INVALID")
    if not isinstance(data["backend_image"], str) or not data["backend_image"]:
        raise FsContractError("MD08_C4A_SCHEDULE_INVALID")
    return data


def parse_last_status_bytes(raw: bytes, *, market: str) -> dict[str, object]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise FsContractError("MD08_C4A_STATUS_INVALID") from exc
    if not isinstance(data, dict):
        raise FsContractError("MD08_C4A_STATUS_INVALID")
    if "market" in data and data.get("market") != market:
        raise FsContractError("MD08_C4A_STATUS_INVALID")
    recorded = data.get("recorded_at")
    status = data.get("status")
    if not isinstance(recorded, str) or not isinstance(status, str) or not status:
        raise FsContractError("MD08_C4A_STATUS_INVALID")
    try:
        parsed = datetime.fromisoformat(recorded)
    except ValueError as exc:
        raise FsContractError("MD08_C4A_STATUS_INVALID") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise FsContractError("MD08_C4A_STATUS_INVALID")
    return data


def resolve_real_dir(path: Path) -> Path:
    """Absolute non-symlink directory identity for alias checks."""
    if not isinstance(path, Path) or not path.is_absolute():
        raise FsContractError("MD08_C4A_PATH_NOT_ABSOLUTE")
    if path.exists() or path.is_symlink():
        try:
            info = path.lstat()
        except OSError as exc:
            raise FsContractError("MD08_C4A_PATH_STAT_FAILED") from exc
        if stat.S_ISLNK(info.st_mode):
            raise FsContractError("MD08_C4A_PATH_SYMLINK_ALIAS")
    try:
        return path.resolve(strict=False)
    except OSError as exc:
        raise FsContractError("MD08_C4A_PATH_RESOLVE_FAILED") from exc


def paths_overlap_or_alias(left: Path, right: Path) -> bool:
    """True when paths are equal, nested, or resolve to the same tree."""
    a = resolve_real_dir(left)
    b = resolve_real_dir(right)
    if a == b:
        return True
    try:
        a.relative_to(b)
        return True
    except ValueError:
        pass
    try:
        b.relative_to(a)
        return True
    except ValueError:
        pass
    return False


def assert_ops_path_separation(
    *,
    source_config_dir: Path,
    projection_dir: Path,
    lock_root: Path | None = None,
) -> None:
    """Reject source=dest, parent/child, and symlink alias relationships."""
    pairs: list[tuple[Path, Path]] = [(source_config_dir, projection_dir)]
    if lock_root is not None:
        pairs.append((source_config_dir, lock_root))
        pairs.append((projection_dir, lock_root))
    for left, right in pairs:
        if paths_overlap_or_alias(left, right):
            raise FsContractError("MD08_C4A_PATH_ALIAS_OR_NESTED")


__all__ = (
    "MAX_JSON_BYTES",
    "SCHEDULE_KEYS",
    "FsContractError",
    "assert_ops_path_separation",
    "parse_last_status_bytes",
    "parse_schedule_bytes",
    "paths_overlap_or_alias",
    "private_mode",
    "resolve_real_dir",
    "validate_private_dir_0700",
)
