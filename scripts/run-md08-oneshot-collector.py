#!/usr/bin/env python3
"""MD08C4-B host launcher for the dedicated oneshot collector (offline).

Plans argv, validates mounts / linked ops snapshot / MD06 headroom / backup
guard under a single common flock. **Real docker run is code-blocked**
(``MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED=True``).

Backup source must be explicit:
  --backup-fixture PATH   synthetic MD08C4B_BACKUP_FIXTURE_V1 JSON, or
  --use-systemctl-backup  live ``systemctl --user show`` (MiniPC only)

Argv-only / blocked-execute paths never leave a residual lock (flock released
on exit). Does not mount docker.sock. Backend docker-exec collect-window stays
blocked separately.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

_REPO = Path(__file__).resolve().parents[1]
_BACKEND = _REPO / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.md08_c4b_oneshot import (  # noqa: E402
    MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED,
    MountPlan,
    OneshotError,
    assert_launch_identity,
    assert_ops_env_rejects_synthetic_mix,
    assert_ops_launcher_allowed,
    build_oneshot_launch_plan,
    docker_run_argv,
    hold_common_launcher_flock,
    load_backup_fixture,
    revalidate_pre_launch,
    snapshot_digest,
    validate_image_digest,
    validate_mount_plan,
)
from app.md08_c5c2_host_admission import validate_host_admission  # noqa: E402
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED  # noqa: E402
from app.md08_md06_observation_writer import (  # noqa: E402
    default_systemctl_show,
)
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
        "--backup-fixture",
        default="",
        help="Explicit synthetic backup fixture JSON (0600)",
    )
    parser.add_argument(
        "--use-systemctl-backup",
        action="store_true",
        help="Read live systemctl --user backup units (ops only)",
    )
    parser.add_argument(
        "--print-argv-only",
        action="store_true",
        help="Validate + print docker argv; never execute",
    )
    parser.add_argument(
        "--allow-execute",
        action="store_true",
        help="Attempt real docker run (still blocked until C4-C)",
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
    if bool(args.backup_fixture) == bool(args.use_systemctl_backup):
        print("MD08C4B_ERROR=MD08_C4B_BACKUP_SOURCE_REQUIRED")
        return 2

    try:
        assert_ops_env_rejects_synthetic_mix(os.environ)
        digest = validate_image_digest(args.image_digest)
        mounts = _mount_plan_from_args(args)
        # Mount identity before any flock create/open (wrong path must not mutate).
        validated = validate_mount_plan(mounts)
        from datetime import datetime, timezone

        # Read authoritative host facts only INSIDE the common flock. The
        # offline launcher never executes Docker; a future execution path
        # must keep this flock held through bounded teardown and cleanup.
        with hold_common_launcher_flock(validated.host_md08_progress):
            plan = build_oneshot_launch_plan(
                image_digest=digest,
                approval_id=args.approval_id,
                mounts=validated,
                hard_timeout_seconds=args.hard_timeout_seconds,
            )
            assert_launch_identity(plan)
            host_deadline = None
            if args.backup_fixture:
                now = datetime.now(timezone.utc)
                backup = load_backup_fixture(Path(args.backup_fixture).resolve(), now=now)
                snapshot = revalidate_pre_launch(
                    mounts=validated, now=now, backup=backup,
                    run_budget_seconds=plan.run_budget_seconds,
                )
            else:
                admission = validate_host_admission(
                    mounts=validated, run_budget_seconds=plan.run_budget_seconds,
                    show=default_systemctl_show,
                )
                snapshot = admission.snapshot
                host_deadline = admission.deadline_monotonic
                print("MD08C5C2_STATUS=HOST_ADMISSION_READONLY_PASS")
            snap_hex = snapshot_digest(snapshot)
            argv = docker_run_argv(
                plan, linked_snapshot_digest=snap_hex,
                host_deadline_monotonic=host_deadline,
            )
            print(
                "MD08C4B_STATUS=PLAN_READY "
                f"RUN_ID={plan.run_id} "
                f"SNAPSHOT={snapshot.generation.generation_id} "
                f"DIGEST={snap_hex} "
                f"BUDGET={plan.run_budget_seconds} "
                f"OPS_BLOCKED={MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED}"
            )
            if args.print_argv_only or not args.allow_execute:
                print("MD08C4B_DOCKER_ARGV=" + " ".join(argv))
                print("MD08C4B_STATUS=ARGV_ONLY_NO_EXEC")
                return 0
            # Ops launcher flip is C5 — still blocked in C4-B/C4-C.
            assert_ops_launcher_allowed()
            print("MD08C4B_ERROR=MD08_C4B_OPS_LAUNCHER_REACHED_EXEC")  # pragma: no cover
            return 1
    except OneshotError as exc:
        print(f"MD08C4B_ERROR={exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
