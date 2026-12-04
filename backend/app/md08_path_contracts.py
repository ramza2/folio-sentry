"""MD08C4-A: canonical host ↔ container path contracts (offline).

Aligns CLI/runtime defaults with MiniPC mounts verified in the MD08C3
read-only preflight. Rejects invented secret roots. Does not create dirs,
mount volumes, issue tokens, or talk to Docker.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

# Container destinations (compose / docker binds).
CONTAINER_KIS_STATE = Path("/run/kis-state")
CONTAINER_KIS_APPKEY = Path("/run/kis/appkey")
CONTAINER_KIS_APPSECRET = Path("/run/kis/appsecret")
CONTAINER_MD08_PROGRESS = Path("/run/md08-progress")
CONTAINER_MD06_RO = Path("/run/md06-ro")

# Forbidden invented roots (preflight FAIL items).
FORBIDDEN_CONTAINER_PREFIXES: tuple[str, ...] = (
    "/run/foliosentry/",
    "/var/foliosentry/",
)

STATE_REL = Path(".local") / "state" / "folio-sentry"
CONFIG_REL = Path(".config") / "folio-sentry"

ENV_MD06_STATE_DIR = "FOLIOSENTRY_MD06_STATE_DIR"
ENV_MD06_RO_DIR = "FOLIOSENTRY_MD06_RO_DIR"
ENV_MD08_PROGRESS_DIR = "FOLIOSENTRY_MD08_PROGRESS_DIR"
ENV_KIS_APPKEY_FILE = "FOLIOSENTRY_KIS_APPKEY_FILE"
ENV_KIS_APPSECRET_FILE = "FOLIOSENTRY_KIS_APPSECRET_FILE"


class PathContractError(RuntimeError):
    """Fixed error code only."""


@dataclass(frozen=True, slots=True)
class Md08PathLayout:
    """Resolved absolute paths for one runtime context (host or container)."""

    kis_shared: Path
    md06_ro: Path
    md08_progress: Path
    kis_appkey: Path
    kis_appsecret: Path
    observation_file: Path

    @property
    def lock_root(self) -> Path:
        return self.kis_shared

    @property
    def schedule_root(self) -> Path:
        return self.md06_ro


def host_state_root(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return (base / STATE_REL).resolve()


def host_config_root(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return (base / CONFIG_REL).resolve()


def host_layout(home: Path | None = None) -> Md08PathLayout:
    state = host_state_root(home)
    config = host_config_root(home)
    kis_shared = state / "kis-shared"
    return Md08PathLayout(
        kis_shared=kis_shared,
        md06_ro=state / "md06-ro-projection",
        md08_progress=state / "md08-progress",
        kis_appkey=config / "kis_appkey",
        kis_appsecret=config / "kis_appsecret",
        observation_file=kis_shared / "md06-host-observation.json",
    )


def container_layout() -> Md08PathLayout:
    return Md08PathLayout(
        kis_shared=CONTAINER_KIS_STATE,
        md06_ro=CONTAINER_MD06_RO,
        md08_progress=CONTAINER_MD08_PROGRESS,
        kis_appkey=CONTAINER_KIS_APPKEY,
        kis_appsecret=CONTAINER_KIS_APPSECRET,
        observation_file=CONTAINER_KIS_STATE / "md06-host-observation.json",
    )


def _env_path(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        raise PathContractError("MD08_C4A_PATH_NOT_ABSOLUTE")
    return path


def reject_forbidden_container_path(path: Path) -> Path:
    if not isinstance(path, Path) or not path.is_absolute():
        raise PathContractError("MD08_C4A_PATH_NOT_ABSOLUTE")
    text = str(path)
    for prefix in FORBIDDEN_CONTAINER_PREFIXES:
        if text == prefix.rstrip("/") or text.startswith(prefix):
            raise PathContractError("MD08_C4A_FORBIDDEN_PATH")
    return path


def default_md06_lock_dir(*, prefer_container: bool | None = None) -> Path:
    """Lock/marker/obs root. Env override wins; else container or host default."""
    override = _env_path(ENV_MD06_STATE_DIR)
    if override is not None:
        return reject_forbidden_container_path(override)
    if prefer_container is True:
        return CONTAINER_KIS_STATE
    if prefer_container is False:
        return host_layout().kis_shared
    if CONTAINER_KIS_STATE.is_dir():
        return CONTAINER_KIS_STATE
    return host_layout().kis_shared


def default_md06_ro_dir(*, prefer_container: bool | None = None) -> Path:
    override = _env_path(ENV_MD06_RO_DIR)
    if override is not None:
        return reject_forbidden_container_path(override)
    if prefer_container is True:
        return CONTAINER_MD06_RO
    if prefer_container is False:
        return host_layout().md06_ro
    if CONTAINER_MD06_RO.is_dir():
        return CONTAINER_MD06_RO
    return host_layout().md06_ro


def default_md08_progress_dir(*, prefer_container: bool | None = None) -> Path:
    override = _env_path(ENV_MD08_PROGRESS_DIR)
    if override is not None:
        return reject_forbidden_container_path(override)
    if prefer_container is True:
        return CONTAINER_MD08_PROGRESS
    if prefer_container is False:
        return host_layout().md08_progress
    if CONTAINER_MD08_PROGRESS.is_dir():
        return CONTAINER_MD08_PROGRESS
    return host_layout().md08_progress


def default_kis_credential_files(
    *, prefer_container: bool | None = None,
) -> tuple[Path, Path]:
    appkey = _env_path(ENV_KIS_APPKEY_FILE)
    appsecret = _env_path(ENV_KIS_APPSECRET_FILE)
    if appkey is not None or appsecret is not None:
        if appkey is None or appsecret is None:
            raise PathContractError("MD08_C4A_CREDENTIAL_PATH_INCOMPLETE")
        return (
            reject_forbidden_container_path(appkey),
            reject_forbidden_container_path(appsecret),
        )
    if prefer_container is True:
        return CONTAINER_KIS_APPKEY, CONTAINER_KIS_APPSECRET
    if prefer_container is False:
        layout = host_layout()
        return layout.kis_appkey, layout.kis_appsecret
    if CONTAINER_KIS_APPKEY.is_file():
        return CONTAINER_KIS_APPKEY, CONTAINER_KIS_APPSECRET
    layout = host_layout()
    return layout.kis_appkey, layout.kis_appsecret


def assert_split_roots(lock_root: Path, schedule_root: Path) -> None:
    """Schedule/status root must not be the same physical path as lock root."""
    if not lock_root.is_absolute() or not schedule_root.is_absolute():
        raise PathContractError("MD08_C4A_PATH_NOT_ABSOLUTE")
    reject_forbidden_container_path(lock_root)
    reject_forbidden_container_path(schedule_root)
    try:
        same = lock_root.resolve() == schedule_root.resolve()
    except OSError:
        same = str(lock_root) == str(schedule_root)
    if same:
        raise PathContractError("MD08_C4A_SPLIT_ROOTS_REQUIRED")


__all__ = (
    "CONTAINER_KIS_APPKEY",
    "CONTAINER_KIS_APPSECRET",
    "CONTAINER_KIS_STATE",
    "CONTAINER_MD06_RO",
    "CONTAINER_MD08_PROGRESS",
    "ENV_KIS_APPKEY_FILE",
    "ENV_KIS_APPSECRET_FILE",
    "ENV_MD06_RO_DIR",
    "ENV_MD06_STATE_DIR",
    "ENV_MD08_PROGRESS_DIR",
    "FORBIDDEN_CONTAINER_PREFIXES",
    "Md08PathLayout",
    "PathContractError",
    "assert_split_roots",
    "container_layout",
    "default_kis_credential_files",
    "default_md06_lock_dir",
    "default_md06_ro_dir",
    "default_md08_progress_dir",
    "host_config_root",
    "host_layout",
    "host_state_root",
    "reject_forbidden_container_path",
)
