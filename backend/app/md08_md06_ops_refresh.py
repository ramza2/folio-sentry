"""MD08C4-A: linked RO projection + observation refresh (fail closed).

Ensures a failed/partial projection cannot leave a prior KNOWN observation
that would authorize MD08 collection. Stdlib-friendly imports only through
projection + writer modules (no SQLAlchemy).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from app.md08_md06_observation_writer import (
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
)

POLICY_VERSION = "MD08C4A_OPS_REFRESH_V1"


class OpsRefreshError(RuntimeError):
    """Fixed error code only."""


@dataclass(frozen=True, slots=True)
class OpsRefreshResult:
    projection: ProjectionPublishResult
    observation: ObservationWriteResult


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
    """Publish complete RO generation then write observation; fail closed both ways."""
    clock = now if now is not None else datetime.now(timezone.utc)
    try:
        projection = publish_md06_ro_projection(
            source_config_dir=source_config_dir,
            projection_dir=projection_dir,
            lock_root=lock_root if lock_root is not None else kis_shared_dir,
            now=clock,
        )
    except Md06RoProjectionError as exc:
        try:
            invalidate_observation_file(kis_shared_dir)
        except ObservationWriterError:
            pass
        raise OpsRefreshError(str(exc)) from exc

    try:
        observation = write_observation_from_systemctl(
            kis_shared_dir,
            show=show,
            now=clock,
            validate_fire=validate_fire,
        )
    except ObservationWriterError as exc:
        # Projection succeeded but observation failed → invalidate both views.
        try:
            invalidate_projection_generation(projection_dir)
        except Md06RoProjectionError:
            pass
        try:
            invalidate_observation_file(kis_shared_dir)
        except ObservationWriterError:
            pass
        raise OpsRefreshError(str(exc)) from exc

    if observation.backup_priority_blocked:
        # Observation file was written as UNCLEAR; keep it (fail closed) and
        # keep projection generation (schedule still valid). Collection blocked
        # by UNCLEAR observation.
        pass
    return OpsRefreshResult(projection=projection, observation=observation)


__all__ = (
    "POLICY_VERSION",
    "OpsRefreshError",
    "OpsRefreshResult",
    "refresh_projection_and_observation",
)
