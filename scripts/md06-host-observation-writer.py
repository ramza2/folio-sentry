#!/usr/bin/env python3
"""Host-only MD06 observation writer (MD08C4-A). Not installed/enabled by merge.

Reads systemctl --user show for collect KR/US timer+service and backup guard,
then atomically writes md06-host-observation.json under kis-shared.
Requires ``--confirm-owner-command``. Templates live under ops/systemd/.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_BACKEND = _REPO / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.md08_md06_observation_writer import (  # noqa: E402
    ObservationWriterError,
    write_observation_from_systemctl,
)
from app.md08_path_contracts import host_layout  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-owner-command", action="store_true")
    parser.add_argument("--kis-shared-dir", default="")
    args = parser.parse_args(argv)
    if not args.confirm_owner_command:
        print("MD08C4A_ERROR=MD08_C4A_OWNER_CONFIRM_REQUIRED")
        return 2
    kis_shared = (
        Path(args.kis_shared_dir)
        if args.kis_shared_dir
        else host_layout().kis_shared
    )
    try:
        result = write_observation_from_systemctl(kis_shared)
    except ObservationWriterError as exc:
        print(f"MD08C4A_ERROR={exc}")
        return 1
    print(
        "MD08C4A_STATUS=OBSERVATION_WRITTEN "
        f"PATH={result.path} "
        f"KR={result.kr.clarity} US={result.us.clarity} "
        f"BACKUP_BLOCKED={'yes' if result.backup_priority_blocked else 'no'} "
        f"AT={result.written_at.isoformat()}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
