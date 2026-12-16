"""MD08C4-B: collector container PID1 entrypoint (supervisor).

Runs as container PID1: load+gate the same linked ops snapshot once, seal
supervisor channel, spawn isolated worker via C3 hard-timeout (TERM→KILL),
reap, and exit. Does not unlock live HTTPS. Synthetic wall-clock is honored
only when SYNTHETIC_INTEGRATION=yes (via resolve_ops_wall_clock). Ops launcher
activation remains C5.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import os
from pathlib import Path
import sys
import time

from app.md08_c5c2_host_admission import (
    ENV_HOST_DEADLINE_MONOTONIC,
    bounded_worker_timeout,
    validate_run_budget,
)
from app.md08_c4b_oneshot import (
    ENV_LINKED_SNAPSHOT_DIGEST,
    ENV_RUN_BUDGET_SECONDS,
    MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5,
    MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED,
    OneshotError,
    load_and_bind_linked_snapshot_for_worker,
    snapshot_digest,
)
from app.md08_collector_runtime import (
    ENV_SYNTHETIC_INTEGRATION,
    ENV_SYNTHETIC_SQLITE,
    ENV_SYNTHETIC_WALL_CLOCK,
    PILOT_SCOPE,
    RuntimeErrorCode,
    build_ops_bundle,
    build_pilot_approval,
    create_pilot_job,
    merge_isolated_env,
    resolve_hard_timeout_seconds,
    resolve_ops_wall_clock,
    run_isolated_worker,
    seal_supervisor_channel,
    worker_argv_for_command,
)
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
from app.md08_long_history_collector import ops_live_https_authorized
from app.md08_path_contracts import (
    CONTAINER_KIS_APPKEY,
    CONTAINER_KIS_APPSECRET,
    CONTAINER_KIS_STATE,
    CONTAINER_MD06_RO,
    CONTAINER_MD08_PROGRESS,
)
from app.md08_process_isolation import ProcessIsolationError
from app.md08_c5f2d2_relay_lifecycle import (
    ENV_SYNTHETIC_RELAY_PROBE, MOUNT_TARGET, PROBE_MARKER, RelayError,
    probe_synthetic_relays,
)
from app.md08_progress_store import instrument_key

# Container path for scratch SQLite (lives on RW progress mount).
CONTAINER_SYNTHETIC_SQLITE = CONTAINER_MD08_PROGRESS / "synthetic.sqlite"
DEFAULT_SYNTHETIC_INSTRUMENT = instrument_key("KR", "005930")


def _synthetic_engine_and_factory():
    """SQLite-only engine+factory — never falls back to production engine."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.md08_collector_runtime import ENV_OPS_LIVE_HTTPS

    if (
        os.environ.get(ENV_OPS_LIVE_HTTPS, "").strip().lower() == "yes"
        or ops_live_https_authorized()
    ):
        raise RuntimeErrorCode("MD08_C3_SYNTHETIC_LIVE_MIX_FORBIDDEN")
    raw = os.environ.get(ENV_SYNTHETIC_SQLITE, "").strip()
    if not raw:
        raise RuntimeErrorCode("MD08_C3_SYNTHETIC_SQLITE_REQUIRED")
    path = Path(raw)
    if not path.is_absolute():
        raise RuntimeErrorCode("MD08_C3_SYNTHETIC_SQLITE_PATH_INVALID")
    if not path.is_file():
        raise RuntimeErrorCode("MD08_C3_SYNTHETIC_SQLITE_MISSING")
    # NullPool so PID1 can dispose cleanly before the worker opens the same file.
    from sqlalchemy.pool import NullPool

    engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _prepare_synthetic_job(
    *,
    approval,
    wall,
    run_budget: float,
) -> None:
    """plan-create + start against scratch SQLite before isolated collect."""
    engine, session_factory = _synthetic_engine_and_factory()
    try:
        if not CONTAINER_MD08_PROGRESS.exists():
            raise RuntimeErrorCode("MD08_C3_PROGRESS_PATH_MISSING")
        target_end = wall().date() if wall is not None else date(2026, 12, 1)
        # Keep pilot plan end stable for fixed-clock harnesses.
        if target_end.year < 2020:
            target_end = date(2026, 12, 1)
        bundle = build_ops_bundle(
            md06_dir=CONTAINER_KIS_STATE,
            progress_dir=CONTAINER_MD08_PROGRESS,
            md06_schedule_dir=CONTAINER_MD06_RO,
            require_split_roots=True,
            session_factory=session_factory,
            approval=approval,
            outbound_https=False,
            allow_new_token=True,
            clock=wall,
        )
        create_pilot_job(bundle.progress, approval=approval, target_end=target_end)
        with bundle.controller.execution_lock():
            bundle.controller.start_or_resume_wait()
        print(
            f"MD08C4B_STATUS=SYNTHETIC_PLAN_START_OK "
            f"END={target_end.isoformat()} BUDGET={run_budget}"
        )
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    started = time.monotonic()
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
    assert MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED is True
    assert MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5 is True

    synth = os.environ.get(ENV_SYNTHETIC_INTEGRATION, "").strip().lower()
    if synth == "yes" and not args.allow_synthetic_harness:
        print("MD08C4B_ERROR=MD08_C4B_SYNTHETIC_MIX_FORBIDDEN")
        return 1
    if os.environ.get(ENV_SYNTHETIC_WALL_CLOCK, "").strip() and synth != "yes":
        print("MD08C4B_ERROR=MD08_C4B_SYNTHETIC_CLOCK_WITHOUT_INTEGRATION")
        return 1

    relay_probe = os.environ.get(ENV_SYNTHETIC_RELAY_PROBE, "")
    if relay_probe not in ("", "yes") or (
            relay_probe == "yes" and (synth != "yes" or not args.allow_synthetic_harness
                                     or os.environ.get("FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED", "").strip().lower() == "yes"
                                     or ops_live_https_authorized())):
        print("MD08C4B_ERROR=MD08_F2D2_SYNTHETIC_PROBE_FORBIDDEN")
        return 1
    from app.md08_c5f4b_protocol import ENV_PROTOCOL, require_ci_protocol, verify_seeded_job
    protocol = os.environ.get(ENV_PROTOCOL, "")
    if protocol not in ("", "yes") or (protocol == "yes" and (
            synth != "yes" or not args.allow_synthetic_harness or relay_probe
            or os.getpid() != 1)):
        print("MD08C4B_ERROR=MD08_F4B1_PROTOCOL_FORBIDDEN")
        return 1
    try:
        if protocol == "yes":
            require_ci_protocol(worker=True)
        approval = build_pilot_approval(args.approval_id)
        if approval.scope != PILOT_SCOPE:
            raise RuntimeErrorCode("MD08_C3_APPROVAL_SCOPE_INVALID")
        timeout = resolve_hard_timeout_seconds(
            args.hard_timeout_seconds if args.hard_timeout_seconds > 0 else None
        )
        expected = os.environ.get(ENV_LINKED_SNAPSHOT_DIGEST, "").strip() or None
        budget_raw = os.environ.get(ENV_RUN_BUDGET_SECONDS, "").strip()
        if not budget_raw:
            raise OneshotError("MD08_C4B_RUN_BUDGET_REQUIRED")
        run_budget = validate_run_budget(float(budget_raw))
        deadline = started + run_budget
        host_deadline_raw = os.environ.get(ENV_HOST_DEADLINE_MONOTONIC, "").strip()
        if synth == "yes" and relay_probe != "yes" and protocol != "yes":
            if host_deadline_raw:
                raise OneshotError("MD08_C5C2_SYNTHETIC_HOST_DEADLINE_FORBIDDEN")
        else:
            if not host_deadline_raw:
                raise OneshotError("MD08_C5C2_HOST_DEADLINE_REQUIRED")
            host_deadline = float(host_deadline_raw)
            # Reject invalid clocks/oversized host deadlines instead of
            # extending the locally computed startup+run budget.
            bounded_worker_timeout(
                requested=timeout, deadline_monotonic=host_deadline,
                now_monotonic=started,
            )
            if host_deadline > deadline:
                raise OneshotError("MD08_C5C2_HOST_DEADLINE_INVALID")
            deadline = host_deadline

        # Synthetic wall clock only when integration=yes (resolver ignores otherwise).
        wall = resolve_ops_wall_clock()
        if synth == "yes":
            if wall is None:
                raise RuntimeErrorCode("MD08_C3_SYNTHETIC_WALL_CLOCK_REQUIRED")
            if not os.environ.get(ENV_SYNTHETIC_SQLITE, "").strip():
                # Default container path when host seeded progress/synthetic.sqlite.
                if CONTAINER_SYNTHETIC_SQLITE.is_file():
                    os.environ[ENV_SYNTHETIC_SQLITE] = str(CONTAINER_SYNTHETIC_SQLITE)
                else:
                    raise RuntimeErrorCode("MD08_C3_SYNTHETIC_SQLITE_REQUIRED")
            now = wall()
        else:
            now = datetime.now(timezone.utc)

        # Single load+gate — digest must match host-bound value; never re-mix.
        snapshot = load_and_bind_linked_snapshot_for_worker(
            projection_dir=CONTAINER_MD06_RO,
            kis_shared_dir=CONTAINER_KIS_STATE,
            now=now,
            run_budget_seconds=run_budget,
            expected_digest=expected,
        )
        bound = snapshot_digest(snapshot)

        if relay_probe == "yes":
            # Fixed synthetic payloads only. The host watchdog independently
            # bounds the attached container and the relay children.
            probe_synthetic_relays(Path(MOUNT_TARGET),
                                   deadline=min(deadline, time.monotonic() + 5.0))
            print(PROBE_MARKER)

        if protocol == "yes":
            # Host fixture issued the exact DB scope under durable pending.
            # Never replace job/attempt in PID1.
            verify_seeded_job(approval, wall=wall)
            print("MD08C4B_STATUS=F4B1_SEEDED_JOB_BOUND")
        elif synth == "yes":
            _prepare_synthetic_job(
                approval=approval, wall=wall, run_budget=run_budget,
            )

        # Startup work consumed part of the whole budget. Reserve TERM,
        # KILL and exit/cleanup allowance before giving the worker time.
        timeout = bounded_worker_timeout(
            requested=timeout, deadline_monotonic=deadline,
            now_monotonic=time.monotonic(),
        )
        channel = seal_supervisor_channel(
            approval=approval,
            allow_synthetic=(synth == "yes" and args.allow_synthetic_harness),
        )
        env = merge_isolated_env(os.environ, approval=approval, channel=channel)
        # Propagate the same digest — worker path must not replace it.
        env[ENV_LINKED_SNAPSHOT_DIGEST] = bound
        env[ENV_RUN_BUDGET_SECONDS] = str(run_budget)
        if synth == "yes":
            env[ENV_SYNTHETIC_INTEGRATION] = "yes"
            env[ENV_SYNTHETIC_SQLITE] = os.environ[ENV_SYNTHETIC_SQLITE]
            if wall is not None:
                env[ENV_SYNTHETIC_WALL_CLOCK] = wall().isoformat()

        instrument = args.instrument.strip() or (
            DEFAULT_SYNTHETIC_INSTRUMENT if synth == "yes" else ""
        )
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
        if instrument:
            child_args.extend(["--instrument", instrument])
        if protocol == "yes":
            if instrument != DEFAULT_SYNTHETIC_INSTRUMENT:
                raise RuntimeErrorCode("MD08_F4B1_INSTRUMENT_DENIED")
            child_argv = [sys.executable, "-m", "app.md08_c5f4b_protocol", approval.approval_id]
        else:
            child_argv = worker_argv_for_command(*child_args)
        result = run_isolated_worker(
            child_argv,
            hard_timeout_seconds=timeout,
            env=env,
            pass_fds=(channel.read_fd,),
        )
    except (RuntimeErrorCode, ProcessIsolationError, ValueError, OneshotError, RelayError, OSError) as exc:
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
        f"GROUP_EXITED={'yes' if result.process_group_exited else 'no'} "
        f"SNAPSHOT_BOUND=yes"
    )
    if time.monotonic() >= deadline:
        print("MD08C4B_ERROR=MD08_C5C2_RUN_DEADLINE_EXCEEDED")
        return 1
    if result.timed_out:
        print("MD08C4B_STATUS=HARD_TIMEOUT")
        return 1
    return 0 if result.exit_code == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
