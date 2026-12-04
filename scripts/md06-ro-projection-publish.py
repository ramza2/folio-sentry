#!/usr/bin/env python3
"""Host-only MD06 RO projection publisher (MD08C4-A). Not installed by merge.

Publishes a complete 3-file generation. Never mutates MD06 source files.
Requires ``--confirm-owner-command``. Optional ``--with-observation`` runs the
linked refresh (invalidates observation on projection failure).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_BACKEND = _REPO / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.md08_md06_ops_refresh import (  # noqa: E402
    OpsRefreshError,
    refresh_projection_and_observation,
)
from app.md08_md06_ro_projection import (  # noqa: E402
    Md06RoProjectionError,
    publish_md06_ro_projection,
)
from app.md08_path_contracts import host_config_root, host_layout  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-owner-command", action="store_true")
    parser.add_argument("--source-config-dir", default="")
    parser.add_argument("--projection-dir", default="")
    parser.add_argument("--lock-root", default="")
    parser.add_argument(
        "--with-observation",
        action="store_true",
        help="Also refresh md06-host-observation.json; fail closed both ways",
    )
    args = parser.parse_args(argv)
    if not args.confirm_owner_command:
        print("MD08C4A_ERROR=MD08_C4A_OWNER_CONFIRM_REQUIRED")
        return 2
    source = (
        Path(args.source_config_dir)
        if args.source_config_dir
        else host_config_root()
    )
    layout = host_layout()
    projection = (
        Path(args.projection_dir) if args.projection_dir else layout.md06_ro
    )
    lock_root = Path(args.lock_root) if args.lock_root else layout.kis_shared
    if args.with_observation:
        try:
            linked = refresh_projection_and_observation(
                source_config_dir=source,
                projection_dir=projection,
                kis_shared_dir=lock_root,
                lock_root=lock_root,
            )
        except OpsRefreshError as exc:
            print(f"MD08C4A_ERROR={exc}")
            return 1
        print(
            "MD08C4A_STATUS=OPS_REFRESHED "
            f"GEN={linked.projection.generation_id} "
            f"KR={linked.observation.kr.clarity} "
            f"US={linked.observation.us.clarity} "
            f"BACKUP_BLOCKED="
            f"{'yes' if linked.observation.backup_priority_blocked else 'no'} "
            f"AT={linked.projection.written_at.isoformat()}"
        )
        return 0
    try:
        result = publish_md06_ro_projection(
            source_config_dir=source,
            projection_dir=projection,
            lock_root=lock_root,
        )
    except Md06RoProjectionError as exc:
        print(f"MD08C4A_ERROR={exc}")
        return 1
    print(
        "MD08C4A_STATUS=PROJECTION_PUBLISHED "
        f"DIR={result.projection_dir} "
        f"GEN={result.generation_id} "
        f"FILES={','.join(result.published)} "
        f"AT={result.written_at.isoformat()}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
