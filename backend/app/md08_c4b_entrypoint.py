"""MD08C4-B: collector container PID1 entrypoint (supervisor).

Runs as container PID1: seals supervisor channel, spawns isolated worker via
existing C3 process hard-timeout (TERM→KILL), reaps, and exits. Does not
unlock live HTTPS. Synthetic wall-clock is rejected unless harness opts in.
"""
from __future__ import annotations

import argparse
import os
import sys

from app.md08_c4b_oneshot import MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED
from app.md08_collector_runtime import (
    ENV_SYNTHETIC_INTEGRATION,
    ENV_SYNTHETIC_WALL_CLOCK,
    PILOT_SCOPE,
    RuntimeErrorCode,
    build_pilot_approval,
    merge_isolated_env,
    resolve_hard_timeout_seconds,
    run_isolated_worker,
    seal_supervisor_channel,
    worker_argv_for_command,
)
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
from app.md08_path_contracts import (
    CONTAINER_KIS_APPKEY,
    CONTAINER_KIS_APPSECRET,
    CONTAINER_KIS_STATE,
    CONTAINER_MD06_RO,
    CONTAINER_MD08_PROGRESS,
)
from app.md08_process_isolation import ProcessIsolationError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-owner-command", action="store_true")
    parser.add_argument("--approval-id", required=True)
    parser.add_argument("--hard-timeout-seconds", type=float, default=0.0)
    parser.add_argument(
        "--allow-synthetic-harness",
        action="store_true",
        help="Permit SYNTHETIC_INTEGRATION inside network=none harness only",
    )
    parser.add_argument("--instrument", default="")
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
    # Document host-launcher block; container PID1 itself may supervise synthetic
    # workers under harness. Real host docker run remains blocked separately.
    assert MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED is True

    synth = os.environ.get(ENV_SYNTHETIC_INTEGRATION, "").strip().lower()
    if synth == "yes" and not args.allow_synthetic_harness:
        print("MD08C4B_ERROR=MD08_C4B_SYNTHETIC_MIX_FORBIDDEN")
        return 1
    if os.environ.get(ENV_SYNTHETIC_WALL_CLOCK, "").strip() and synth != "yes":
        print("MD08C4B_ERROR=MD08_C4B_SYNTHETIC_CLOCK_WITHOUT_INTEGRATION")
        return 1

    try:
        approval = build_pilot_approval(args.approval_id)
        if approval.scope != PILOT_SCOPE:
            raise RuntimeErrorCode("MD08_C3_APPROVAL_SCOPE_INVALID")
        timeout = resolve_hard_timeout_seconds(
            args.hard_timeout_seconds if args.hard_timeout_seconds > 0 else None
        )
        channel = seal_supervisor_channel(
            approval=approval,
            allow_synthetic=(synth == "yes" and args.allow_synthetic_harness),
        )
        env = merge_isolated_env(os.environ, approval=approval, channel=channel)
        child_args = [
            "collect-window",
            "--approval-id", approval.approval_id,
            "--confirm-owner-command",
            "--md06-dir", str(CONTAINER_KIS_STATE),
            "--md06-ro-dir", str(CONTAINER_MD06_RO),
            "--progress-dir", str(CONTAINER_MD08_PROGRESS),
            "--require-split-roots",
            "--appkey-file", str(CONTAINER_KIS_APPKEY),
            "--appsecret-file", str(CONTAINER_KIS_APPSECRET),
        ]
        if args.instrument:
            child_args.extend(["--instrument", args.instrument])
        result = run_isolated_worker(
            worker_argv_for_command(*child_args),
            hard_timeout_seconds=timeout,
            env=env,
            pass_fds=(channel.read_fd,),
        )
    except (RuntimeErrorCode, ProcessIsolationError, ValueError) as exc:
        code = str(exc) if str(exc).startswith("MD08_") else "MD08_C4B_SUPERVISOR_FAILED"
        print(f"MD08C4B_ERROR={code}")
        return 1

    if result.stdout:
        for line in result.stdout.splitlines():
            if line.startswith("MD08C3_") or line.startswith("MD08C4B_"):
                print(line)
    print(
        "MD08C4B_STATUS=ONESHOT_SUPERVISOR_DONE "
        f"EXIT={result.exit_code} "
        f"TIMEOUT={'yes' if result.timed_out else 'no'} "
        f"GROUP_EXITED={'yes' if result.process_group_exited else 'no'}"
    )
    if result.timed_out:
        print("MD08C4B_STATUS=HARD_TIMEOUT")
        return 1
    return 0 if result.exit_code == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
