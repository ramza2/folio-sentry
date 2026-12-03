"""MD08C3 owner-only CLI: plan / status / start / pause / resume / recover / cancel.

Default OFF. Read-only for plan/status. Mutating commands require explicit
approval id + fixed pilot scope. No auto retry/schedule/resume. Live HTTPS
collect remains blocked unless separate ops approval envs are set — this PR
does not activate MiniPC collection.

Safe stdout: status/counts/error codes only (no tokens/creds/bodies/OHLCV).
"""
from __future__ import annotations

import argparse
from datetime import date
import os
from pathlib import Path
import sys
from typing import Callable

from sqlalchemy.orm import Session

from app.md08_collector_runtime import (
    ENV_OPS_LIVE_HTTPS,
    ENV_OWNER_APPROVAL_ID,
    PILOT_SCOPE,
    RuntimeErrorCode,
    build_ops_bundle,
    build_pilot_approval,
    plan_pilot_job,
    require_private_progress_dir,
    run_isolated_worker,
    safe_status_line,
    verify_runtime_gates,
    worker_argv_for_command,
)
from app.md08_execution_safety import ENV_ENABLED, ExecutionSafetyError
from app.md08_long_history_collector import CollectorError, ops_live_https_authorized
from app.md08_md06_observation import (
    Md06ObservationError,
    validate_shared_state_directory,
)
from app.md08_progress_store import ProgressStoreError, instrument_key
from app.md08_process_isolation import ProcessIsolationError

READ_ONLY = frozenset({"plan", "status"})
MUTATING = frozenset({"start", "pause", "resume", "recover", "cancel", "collect-window"})


def _default_md06_dir() -> Path:
    return Path(os.environ.get(
        "FOLIOSENTRY_MD06_STATE_DIR",
        str(Path.home() / ".config" / "folio-sentry" / "kis-shared"),
    ))


def _default_progress_dir() -> Path:
    return Path(os.environ.get(
        "FOLIOSENTRY_MD08_PROGRESS_DIR",
        str(Path.home() / ".config" / "folio-sentry" / "md08-progress"),
    ))


def _print_code(code: str, exit_code: int = 1) -> int:
    print(f"MD08C3_ERROR={code}")
    return exit_code


def _session_factory_from_env() -> Callable[[], Session]:
    """Ops session factory via app.database engine (no FakeStore)."""
    from sqlalchemy.orm import sessionmaker

    from app.database import get_engine

    factory = sessionmaker(bind=get_engine(), autoflush=False, autocommit=False)
    return factory


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.md08_collector_cli",
        description=__doc__,
    )
    parser.add_argument(
        "command",
        choices=sorted(READ_ONLY | MUTATING | {"worker-echo"}),
        help="Owner CLI command",
    )
    parser.add_argument(
        "--approval-id",
        default=os.environ.get(ENV_OWNER_APPROVAL_ID, ""),
        help="Explicit owner approval id (required for mutating cmds)",
    )
    parser.add_argument(
        "--target-end",
        default="",
        help="Inclusive plan end date YYYY-MM-DD (plan only)",
    )
    parser.add_argument(
        "--instrument",
        default="",
        help="KR:005930 or US:AAPL for resume/recover/collect-window",
    )
    parser.add_argument(
        "--md06-dir",
        default="",
        help="Absolute 0700 MD06/KIS shared state directory",
    )
    parser.add_argument(
        "--progress-dir",
        default="",
        help="Absolute 0700 MD08 progress directory",
    )
    parser.add_argument(
        "--confirm-owner-command",
        action="store_true",
        help="Required for mutating commands (no auto)",
    )
    parser.add_argument(
        "--isolated",
        action="store_true",
        help="Run mutating work under process hard timeout (parent)",
    )
    parser.add_argument(
        "--hard-timeout-seconds",
        type=float,
        default=0.0,
        help="Override process hard timeout when --isolated",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command

    # Synthetic child helper for process-isolation unit tests only.
    if command == "worker-echo":
        print("MD08C3_WORKER_ECHO_OK")
        return 0

    md06_dir = Path(args.md06_dir) if args.md06_dir else _default_md06_dir()
    progress_dir = Path(args.progress_dir) if args.progress_dir else _default_progress_dir()

    try:
        validate_shared_state_directory(md06_dir)
        # Progress dir may be created by owner beforehand; plan can create job file.
        if progress_dir.exists():
            require_private_progress_dir(progress_dir)
        elif command != "plan":
            raise RuntimeErrorCode("MD08_C3_PROGRESS_PATH_MISSING")
    except (Md06ObservationError, RuntimeErrorCode) as exc:
        return _print_code(str(exc))

    if command in MUTATING and not args.confirm_owner_command:
        return _print_code("MD08_C3_OWNER_CONFIRM_REQUIRED")

    if not args.approval_id:
        return _print_code("MD08_C3_APPROVAL_ID_REQUIRED")
    try:
        approval = build_pilot_approval(args.approval_id)
    except RuntimeErrorCode as exc:
        return _print_code(str(exc))

    # Tamper / wrong scope guards
    if approval.scope != PILOT_SCOPE:
        return _print_code("MD08_C3_APPROVAL_SCOPE_INVALID")

    if command in MUTATING and command != "plan":
        if os.environ.get(ENV_ENABLED, "no").strip().lower() != "yes":
            return _print_code("MD08_C3_DISABLED")

    # Parent isolation wrapper for mutating collect/start paths.
    if args.isolated and command in {"start", "collect-window"}:
        child_args = [
            command,
            "--approval-id", approval.approval_id,
            "--confirm-owner-command",
            "--md06-dir", str(md06_dir),
            "--progress-dir", str(progress_dir),
        ]
        if args.instrument:
            child_args.extend(["--instrument", args.instrument])
        env = dict(os.environ)
        env[ENV_OWNER_APPROVAL_ID] = approval.approval_id
        try:
            result = run_isolated_worker(
                worker_argv_for_command(*child_args),
                hard_timeout_seconds=(
                    args.hard_timeout_seconds if args.hard_timeout_seconds > 0 else None
                ),
                env=env,
            )
        except (RuntimeErrorCode, ProcessIsolationError) as exc:
            return _print_code(str(exc))
        if result.stdout:
            print(result.stdout)
        if result.timed_out:
            print("MD08C3_STATUS=HARD_TIMEOUT")
            return 1
        return result.exit_code

    # Read-only / mutating handlers that stay in-process (no live HTTPS by default).
    try:
        if command == "plan":
            if not args.target_end:
                return _print_code("MD08_C3_TARGET_END_REQUIRED")
            try:
                target_end = date.fromisoformat(args.target_end)
            except ValueError:
                return _print_code("MD08_C3_TARGET_END_INVALID")
            if not progress_dir.exists():
                progress_dir.mkdir(mode=0o700, parents=False)
                require_private_progress_dir(progress_dir)
            from app.md08_progress_store import Md08ProgressStore

            store = Md08ProgressStore(progress_dir)
            job = plan_pilot_job(store, approval=approval, target_end=target_end)
            print(
                f"MD08C3_STATUS={job.state} JOB={job.job_id} "
                f"SCOPE={job.approval_scope} DEPTH={job.target_depth}"
            )
            return 0

        # Remaining commands need session factory + bundle (still default-off live).
        session_factory = _session_factory_from_env()
        bundle = build_ops_bundle(
            md06_dir=md06_dir,
            progress_dir=progress_dir,
            session_factory=session_factory,
            approval=approval,
            outbound_https=False,  # PR default: zero outbound KIS
        )

        if command == "status":
            print(safe_status_line(bundle.status()))
            print(
                f"OPS_LIVE_ENV={'yes' if ops_live_https_authorized() else 'no'} "
                f"OPS_FLAG={os.environ.get(ENV_OPS_LIVE_HTTPS, 'no')}"
            )
            return 0

        verify_runtime_gates(approval=approval, require_ops_live=False)

        if command == "start":
            with bundle.controller.execution_lock():
                job = bundle.controller.start_or_resume_wait()
            print(f"MD08C3_STATUS={job.state} PAUSE={job.pause_reason or 'none'}")
            return 0

        if command == "pause":
            with bundle.controller.execution_lock():
                job = bundle.controller.pause_wait(reason="MD08_PAUSED")
            print(f"MD08C3_STATUS={job.state} PAUSE={job.pause_reason or 'none'}")
            return 0

        if command == "cancel":
            with bundle.controller.execution_lock():
                job = bundle.controller.cancel()
            print(f"MD08C3_STATUS={job.state}")
            return 0

        if command in {"resume", "recover", "collect-window"}:
            key = args.instrument.strip()
            if key not in (
                instrument_key("KR", "005930"),
                instrument_key("US", "AAPL"),
            ):
                return _print_code("MD08_C3_INSTRUMENT_OUTSIDE_PILOT")
            with bundle.controller.execution_lock():
                if command == "resume":
                    job = bundle.controller.resume_http_replay(key)
                    print(f"MD08C3_STATUS={job.state} REPLAY={key}")
                    return 0
                if command == "recover":
                    job = bundle.controller.recover_stale_running(key)
                    print(f"MD08C3_STATUS={job.state} RECOVER={key}")
                    return 0
                # collect-window: blocked unless ops live authorized (default no).
                if not ops_live_https_authorized():
                    return _print_code("MD08_C3_OPS_LIVE_NOT_AUTHORIZED")
                return _print_code("MD08_C3_LIVE_COLLECT_REQUIRES_SEPARATE_APPROVAL")

        return _print_code("MD08_C3_COMMAND_UNKNOWN")
    except (
        RuntimeErrorCode,
        CollectorError,
        ExecutionSafetyError,
        ProgressStoreError,
        Md06ObservationError,
        ProcessIsolationError,
    ) as exc:
        return _print_code(str(exc))
    except Exception:
        return _print_code("MD08_C3_INTERNAL_ERROR")


if __name__ == "__main__":
    sys.exit(main())
