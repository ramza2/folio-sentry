#!/usr/bin/env python3
"""MD08C4-B host launcher for the dedicated oneshot collector (offline).

Plans argv, validates mounts / linked ops snapshot / MD06 headroom / backup
guard, and refuses duplicate run locks. **Real docker run is code-blocked**
in this PR (``MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED=True``). Flip only in a
separate C4-C activation after MiniPC T1–T14 PASS + owner approval.

Does not mount docker.sock. Does not touch Backend/Frontend/MD06 containers.
Backend docker-exec ``collect-window`` remains blocked separately.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

# Allow importing backend app modules when run from repo root offline tests.
_REPO = Path(__file__).resolve().parents[1]
_BACKEND = _REPO / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.md08_c4b_oneshot import (  # noqa: E402
    MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED,
    MountPlan,
    OneshotError,
    acquire_run_lock,
    assert_ops_env_rejects_synthetic_mix,
    assert_ops_launcher_allowed,
    build_oneshot_launch_plan,
    docker_run_argv,
    release_run_lock,
    revalidate_pre_launch,
    validate_image_digest,
)
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED  # noqa: E402
from app.md08_md06_observation_writer import BackupGuardSnapshot  # noqa: E402
from app.md08_path_contracts import container_layout  # noqa: E402


def _mount_plan_from_args(args: argparse.Namespace) -> MountPlan:
    layout = container_layout()
    return MountPlan(
        host_kis_shared=Path(args.kis_shared).resolve(),
        host_md06_ro=Path(args.md06_ro).resolve(),
        host_md08_progress=Path(args.progress).resolve(),
        host_kis_appkey=Path(args.appkey).resolve(),
        host_kis_appsecret=Path(args.appsecret).resolve(),
        container_kis_state=layout.kis_shared,
        container_md06_ro=layout.md06_ro,
        container_md08_progress=layout.md08_progress,
        container_kis_appkey=layout.kis_appkey,
        container_kis_appsecret=layout.kis_appsecret,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-owner-command", action="store_true")
    parser.add_argument("--approval-id", required=True)
    parser.add_argument("--image-digest", required=True)
    parser.add_argument("--kis-shared", required=True)
    parser.add_argument("--md06-ro", required=True)
    parser.add_argument("--progress", required=True)
    parser.add_argument("--appkey", required=True)
    parser.add_argument("--appsecret", required=True)
    parser.add_argument("--hard-timeout-seconds", type=float, default=60.0)
    parser.add_argument(
        "--print-argv-only",
        action="store_true",
        help="Validate + print docker argv; never execute (default for this PR)",
    )
    parser.add_argument(
        "--allow-execute",
        action="store_true",
        help="Attempt real docker run (still blocked by MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED)",
    )
    args = parser.parse_args(argv)

    if not args.confirm_owner_command:
        print("MD08C4B_ERROR=MD08_C4B_OWNER_CONFIRM_REQUIRED")
        return 2
    if os.geteuid() == 0:
        print("MD08C4B_ERROR=MD08_C4B_ROOT_FORBIDDEN")
        return 2
    if MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is not False:
        print("MD08C4B_ERROR=MD08_C3_LIVE_HTTPS_CONSTANT_TAMPERED")
        return 1

    lock_path: Path | None = None
    try:
        assert_ops_env_rejects_synthetic_mix(os.environ)
        digest = validate_image_digest(args.image_digest)
        mounts = _mount_plan_from_args(args)
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        # Offline Draft: quiet KNOWN backup placeholder for argv planning only.
        # C4-C MiniPC must replace with observe_backup_guard(systemctl --user show).
        backup = BackupGuardSnapshot(
            timer_active=False,
            service_active=False,
            unit_file_state="disabled",
            next_fire_at=None,
            observed_at=now,
            clarity="KNOWN",
            imminent=False,
        )
        plan = build_oneshot_launch_plan(
            image_digest=digest,
            approval_id=args.approval_id,
            mounts=mounts,
            hard_timeout_seconds=args.hard_timeout_seconds,
        )
        snapshot = revalidate_pre_launch(
            mounts=mounts,
            now=now,
            backup=backup,
            run_budget_seconds=plan.run_budget_seconds,
        )
        lock_path = acquire_run_lock(mounts.host_md08_progress, plan.run_id)
        argv = docker_run_argv(plan)
        print(
            "MD08C4B_STATUS=PLAN_READY "
            f"RUN_ID={plan.run_id} "
            f"SNAPSHOT={snapshot.generation.generation_id} "
            f"BUDGET={plan.run_budget_seconds} "
            f"OPS_BLOCKED={MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED}"
        )
        if args.print_argv_only or not args.allow_execute:
            print("MD08C4B_DOCKER_ARGV=" + " ".join(argv))
            print("MD08C4B_STATUS=ARGV_ONLY_NO_EXEC")
            return 0
        # Real execution path — still fail-closed in this Draft.
        assert_ops_launcher_allowed()
        print("MD08C4B_ERROR=MD08_C4B_OPS_LAUNCHER_REACHED_EXEC")  # pragma: no cover
        return 1
    except OneshotError as exc:
        print(f"MD08C4B_ERROR={exc}")
        return 1
    finally:
        if lock_path is not None and (args.print_argv_only or not args.allow_execute):
            try:
                release_run_lock(lock_path)
            except OneshotError as exc:
                print(f"MD08C4B_ERROR={exc}")
                return 1


if __name__ == "__main__":
    sys.exit(main())
