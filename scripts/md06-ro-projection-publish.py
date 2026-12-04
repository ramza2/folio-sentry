#!/usr/bin/env python3
"""Host-only MD06 RO projection publisher (MD08C4-A). Not installed by merge.

Copies md06-schedule.json and md06-last-{KR,US}.json into the private
projection directory. Never mounts or reads KIS secrets. Requires
``--confirm-owner-command``.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow running from a checkout without installing the package.
_REPO = Path(__file__).resolve().parents[1]
_BACKEND = _REPO / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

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
    try:
        result = publish_md06_ro_projection(
            source_config_dir=source,
            projection_dir=projection,
            lock_root=lock_root,
            require_schedule=True,
        )
    except Md06RoProjectionError as exc:
        print(f"MD08C4A_ERROR={exc}")
        return 1
    print(
        "MD08C4A_STATUS=PROJECTION_PUBLISHED "
        f"DIR={result.projection_dir} "
        f"FILES={','.join(result.published) or '-'} "
        f"SKIPPED={','.join(result.skipped_missing) or '-'} "
        f"AT={result.written_at.isoformat()}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
