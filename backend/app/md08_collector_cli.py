"""MD08C3 owner-only CLI (default OFF).

Read-only: ``plan`` (preview), ``status``.
Mutating: ``plan-create``, ``start``, ``pause``, ``resume``, ``recover``,
``cancel``, ``collect-window`` (supervisor-isolated + inherited FD only).

Live collect requires ``--isolated`` supervisor → worker with sealed permit FD.
``--isolated`` never overwrites a pre-set mismatched ``FOLIOSENTRY_MD08_OWNER_APPROVAL_ID``.
"""
from __future__ import annotations

import argparse
from datetime import date
import os
from pathlib import Path
import sys
from typing import Callable

from sqlalchemy.orm import Session

from app.kis_readonly import TOKEN_PATH, KisCredentials
from app.md08_collector_runtime import (
    ENV_OPS_LIVE_HTTPS,
    ENV_OWNER_APPROVAL_ID,
    ENV_SUPERVISOR_FD,
    ENV_SYNTHETIC_INTEGRATION,
    ENV_SYNTHETIC_SQLITE,
    PILOT_SCOPE,
    RuntimeErrorCode,
    build_ops_bundle,
    build_pilot_approval,
    collect_one_window_ops,
    create_pilot_job,
    merge_isolated_env,
    preview_pilot_plan,
    require_private_progress_dir,
    require_supervisor_permit,
    resolve_hard_timeout_seconds,
    resolve_ops_wall_clock,
    run_isolated_worker,
    safe_status_line,
    seal_supervisor_channel,
    verify_runtime_gates,
    worker_argv_for_command,
)
from app.md08_execution_safety import ENV_ENABLED, ExecutionSafetyError
from app.md08_long_history_collector import CollectorError, ops_live_https_authorized
from app.md08_md06_observation import (
    Md06ObservationError,
    validate_shared_state_directory,
)
from app.md08_path_contracts import (
    PathContractError,
    default_md06_lock_dir,
    default_md06_ro_dir as path_default_md06_ro_dir,
    default_md08_progress_dir,
    reject_forbidden_container_path,
)
from app.md08_progress_store import Md08ProgressStore, ProgressStoreError, instrument_key
from app.md08_process_isolation import ProcessIsolationError

READ_ONLY = frozenset({"plan", "status"})
MUTATING = frozenset({
    "plan-create", "start", "pause", "resume", "recover", "cancel", "collect-window",
})


class _SyntheticEmptyTransport:
    """In-process/subprocess synthetic transport — zero network outbound."""

    md08c2_synthetic_transport = True
    md08c2_cancellable = True
    calls: list[tuple[str, str]]

    def __init__(self) -> None:
        self.calls = []

    def cancel_in_flight(self) -> None:
        return None

    def __call__(self, method, path, headers, params=None, body=None):
        self.calls.append((method, path))
        if path == TOKEN_PATH:
            return {"access_token": "synthetic-token-123456", "expires_in": 86400}
        return {"rt_cd": "0", "output2": []}


def _default_md06_dir() -> Path:
    return default_md06_lock_dir()


def _default_md06_ro_dir() -> Path:
    return path_default_md06_ro_dir()


def _default_progress_dir() -> Path:
    return default_md08_progress_dir()


def _print_code(code: str, exit_code: int = 1) -> int:
    print(f"MD08C3_ERROR={code}")
    return exit_code


def _session_factory_from_env() -> Callable[[], Session]:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    synthetic = (
        os.environ.get(ENV_SYNTHETIC_INTEGRATION, "").strip().lower() == "yes"
    )
    synth = os.environ.get(ENV_SYNTHETIC_SQLITE, "").strip()
    if synthetic:
        # Synthetic must never fall back to the production/engine DB.
        if not synth:
            raise RuntimeErrorCode("MD08_C3_SYNTHETIC_SQLITE_REQUIRED")
        # Env ops-live flag or activation path both count as mix (fail closed).
        if (
            os.environ.get(ENV_OPS_LIVE_HTTPS, "").strip().lower() == "yes"
            or ops_live_https_authorized()
        ):
            raise RuntimeErrorCode("MD08_C3_SYNTHETIC_LIVE_MIX_FORBIDDEN")
        path = Path(synth)
        if not path.is_absolute():
            raise RuntimeErrorCode("MD08_C3_SYNTHETIC_SQLITE_PATH_INVALID")
        if not path.is_file():
            raise RuntimeErrorCode("MD08_C3_SYNTHETIC_SQLITE_MISSING")
        engine = create_engine(f"sqlite:///{path}")
        return sessionmaker(bind=engine, autoflush=False, autocommit=False)
    if synth:
        raise RuntimeErrorCode("MD08_C3_SYNTHETIC_SQLITE_WITHOUT_INTEGRATION")

    from app.database import get_engine

    return sessionmaker(bind=get_engine(), autoflush=False, autocommit=False)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.md08_collector_cli",
        description=__doc__,
    )
    parser.add_argument(
        "command",
        choices=sorted(READ_ONLY | MUTATING | {"worker-echo"}),
    )
    parser.add_argument(
        "--approval-id",
        default="",
        help="Explicit owner approval id (required; never silently taken from env alone for mutate)",
    )
    parser.add_argument("--target-end", default="")
    parser.add_argument("--instrument", default="")
    parser.add_argument(
        "--md06-dir",
        default="",
        help="Lock/marker/observation root (container default /run/kis-state)",
    )
    parser.add_argument(
        "--md06-ro-dir",
        default="",
        help="Schedule/last-status RO projection (container default /run/md06-ro)",
    )
    parser.add_argument(
        "--progress-dir",
        default="",
        help="MD08 progress dir (container default /run/md08-progress)",
    )
    parser.add_argument(
        "--require-split-roots",
        action="store_true",
        help="Fail closed unless schedule RO root differs from lock root",
    )
    parser.add_argument("--confirm-owner-command", action="store_true")
    parser.add_argument(
        "--isolated",
        action="store_true",
        help="Required supervisor path for collect-window; optional for start",
    )
    parser.add_argument(
        "--hard-timeout-seconds",
        type=float,
        default=0.0,
        help="Override hard timeout (clamped; cannot exceed MD06 headroom cap)",
    )
    parser.add_argument(
        "--appkey-file",
        default="",
        help="Absolute 0600 KIS appkey path (live collect-window worker only)",
    )
    parser.add_argument(
        "--appsecret-file",
        default="",
        help="Absolute 0600 KIS appsecret path (live collect-window worker only)",
    )
    return parser


def _resolve_approval_id(args_approval: str) -> str:
    cli_id = (args_approval or "").strip()
    env_id = os.environ.get(ENV_OWNER_APPROVAL_ID, "").strip()
    if not cli_id and not env_id:
        raise RuntimeErrorCode("MD08_C3_APPROVAL_ID_REQUIRED")
    if cli_id and env_id and cli_id != env_id:
        raise RuntimeErrorCode("MD08_C3_APPROVAL_ID_ENV_CONFLICT")
    return cli_id or env_id


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command

    if command == "worker-echo":
        print("MD08C3_WORKER_ECHO_OK")
        return 0

    try:
        md06_dir = Path(args.md06_dir) if args.md06_dir else _default_md06_dir()
        md06_ro_dir = Path(args.md06_ro_dir) if args.md06_ro_dir else _default_md06_ro_dir()
        progress_dir = (
            Path(args.progress_dir) if args.progress_dir else _default_progress_dir()
        )
        reject_forbidden_container_path(md06_dir)
        reject_forbidden_container_path(md06_ro_dir)
        reject_forbidden_container_path(progress_dir)
    except PathContractError as exc:
        return _print_code(str(exc))

    try:
        validate_shared_state_directory(md06_dir)
        if md06_ro_dir.exists():
            validate_shared_state_directory(md06_ro_dir)
        elif args.require_split_roots:
            raise RuntimeErrorCode("MD08_C4A_MD06_RO_MISSING")
        if progress_dir.exists():
            require_private_progress_dir(progress_dir)
        elif command not in {"plan", "plan-create"}:
            raise RuntimeErrorCode("MD08_C3_PROGRESS_PATH_MISSING")
    except (Md06ObservationError, RuntimeErrorCode) as exc:
        return _print_code(str(exc))

    if command in MUTATING and not args.confirm_owner_command:
        return _print_code("MD08_C3_OWNER_CONFIRM_REQUIRED")

    try:
        approval_id = _resolve_approval_id(args.approval_id)
        approval = build_pilot_approval(approval_id)
    except RuntimeErrorCode as exc:
        return _print_code(str(exc))

    if approval.scope != PILOT_SCOPE:
        return _print_code("MD08_C3_APPROVAL_SCOPE_INVALID")

    if command in MUTATING and command != "plan-create":
        if os.environ.get(ENV_ENABLED, "no").strip().lower() != "yes":
            if command != "plan-create":
                return _print_code("MD08_C3_DISABLED")

    # Supervisor isolation for collect-window (mandatory) and optional start.
    if args.isolated and command in {"start", "collect-window"}:
        try:
            timeout = resolve_hard_timeout_seconds(
                args.hard_timeout_seconds if args.hard_timeout_seconds > 0 else None
            )
        except (RuntimeErrorCode, ProcessIsolationError, ValueError) as exc:
            return _print_code(
                str(exc) if str(exc).startswith("MD08_") else "MD08_C3_HARD_TIMEOUT_INVALID"
            )

        synthetic = (
            command == "collect-window"
            and os.environ.get(ENV_SYNTHETIC_INTEGRATION, "").strip().lower() == "yes"
        )
        try:
            channel = seal_supervisor_channel(
                approval=approval, allow_synthetic=synthetic,
            )
            env = merge_isolated_env(os.environ, approval=approval, channel=channel)
        except RuntimeErrorCode as exc:
            return _print_code(str(exc))

        child_args = [
            command,
            "--approval-id", approval.approval_id,
            "--confirm-owner-command",
            "--md06-dir", str(md06_dir),
            "--md06-ro-dir", str(md06_ro_dir),
            "--progress-dir", str(progress_dir),
        ]
        if args.require_split_roots:
            child_args.append("--require-split-roots")
        if args.instrument:
            child_args.extend(["--instrument", args.instrument])
        if args.appkey_file:
            try:
                reject_forbidden_container_path(Path(args.appkey_file))
            except PathContractError as exc:
                return _print_code(str(exc))
            child_args.extend(["--appkey-file", args.appkey_file])
        if args.appsecret_file:
            try:
                reject_forbidden_container_path(Path(args.appsecret_file))
            except PathContractError as exc:
                return _print_code(str(exc))
            child_args.extend(["--appsecret-file", args.appsecret_file])
        try:
            result = run_isolated_worker(
                worker_argv_for_command(*child_args),
                hard_timeout_seconds=timeout,
                env=env,
                pass_fds=(channel.read_fd,),
            )
        except (RuntimeErrorCode, ProcessIsolationError) as exc:
            return _print_code(str(exc))
        if result.stdout:
            for line in result.stdout.splitlines():
                if line.startswith("MD08C3_"):
                    print(line)
        if result.timed_out:
            print("MD08C3_STATUS=HARD_TIMEOUT")
            return 1
        return result.exit_code

    # collect-window without --isolated requires inherited supervisor FD.
    if command == "collect-window" and not args.isolated:
        if not os.environ.get(ENV_SUPERVISOR_FD, "").strip():
            return _print_code("MD08_C3_SUPERVISOR_FD_REQUIRED")

    try:
        if command == "plan":
            if not args.target_end:
                return _print_code("MD08_C3_TARGET_END_REQUIRED")
            try:
                target_end = date.fromisoformat(args.target_end)
            except ValueError:
                return _print_code("MD08_C3_TARGET_END_INVALID")
            preview = preview_pilot_plan(approval=approval, target_end=target_end)
            counts = " ".join(
                f"{k}={preview.window_counts[k]}" for k in sorted(preview.window_counts)
            )
            print(
                f"MD08C3_STATUS=PLAN_PREVIEW APPROVAL={preview.approval_id} "
                f"SCOPE={preview.scope} END={preview.target_end.isoformat()} "
                f"DURABLE=no {counts}"
            )
            return 0

        if command == "plan-create":
            if os.environ.get(ENV_ENABLED, "no").strip().lower() != "yes":
                return _print_code("MD08_C3_DISABLED")
            if not args.target_end:
                return _print_code("MD08_C3_TARGET_END_REQUIRED")
            try:
                target_end = date.fromisoformat(args.target_end)
            except ValueError:
                return _print_code("MD08_C3_TARGET_END_INVALID")
            if not progress_dir.exists():
                progress_dir.mkdir(mode=0o700, parents=False)
                require_private_progress_dir(progress_dir)
            store = Md08ProgressStore(progress_dir)
            job = create_pilot_job(store, approval=approval, target_end=target_end)
            print(
                f"MD08C3_STATUS={job.state} JOB={job.job_id} "
                f"SCOPE={job.approval_scope} DEPTH={job.target_depth} DURABLE=yes"
            )
            return 0

        session_factory = _session_factory_from_env()
        outbound = (
            command == "collect-window"
            and ops_live_https_authorized()
            and not (
                os.environ.get(ENV_SYNTHETIC_INTEGRATION, "").strip().lower() == "yes"
            )
        )
        schedule_dir = md06_ro_dir if md06_ro_dir.exists() else None
        wall = resolve_ops_wall_clock()
        # When PID1 bound a linked snapshot digest, worker must re-validate the
        # same payload (no second-mix) before any mutating collect path.
        expected_digest = os.environ.get(
            "FOLIOSENTRY_MD08_C4B_LINKED_SNAPSHOT_DIGEST", "",
        ).strip()
        if expected_digest:
            from datetime import datetime, timezone

            from app.md08_c4b_oneshot import (
                ENV_RUN_BUDGET_SECONDS,
                OneshotError,
                load_and_bind_linked_snapshot_for_worker,
            )

            now = wall() if wall is not None else datetime.now(timezone.utc)
            budget_raw = os.environ.get(ENV_RUN_BUDGET_SECONDS, "").strip()
            if not budget_raw:
                return _print_code("MD08_C4B_RUN_BUDGET_REQUIRED")
            try:
                load_and_bind_linked_snapshot_for_worker(
                    projection_dir=md06_ro_dir,
                    kis_shared_dir=md06_dir,
                    now=now,
                    run_budget_seconds=float(budget_raw),
                    expected_digest=expected_digest,
                )
            except OneshotError as exc:
                return _print_code(str(exc))
        bundle = build_ops_bundle(
            md06_dir=md06_dir,
            progress_dir=progress_dir,
            session_factory=session_factory,
            approval=approval,
            outbound_https=outbound,
            md06_schedule_dir=schedule_dir,
            require_split_roots=bool(args.require_split_roots),
            clock=wall,
            expected_snapshot_digest=expected_digest or None,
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
            if command == "resume":
                with bundle.controller.execution_lock():
                    job = bundle.controller.resume_http_replay(key)
                print(f"MD08C3_STATUS={job.state} REPLAY={key}")
                return 0
            if command == "recover":
                with bundle.controller.execution_lock():
                    job = bundle.controller.recover_stale_running(key)
                print(f"MD08C3_STATUS={job.state} RECOVER={key}")
                return 0

            # collect-window worker — FD-adopted permit required.
            permit = require_supervisor_permit(None, approval=approval)
            job = bundle.progress.load_job()
            if job.approval_id != approval.approval_id:
                return _print_code("MD08_C3_JOB_APPROVAL_MISMATCH")
            if permit.allow_synthetic:
                if ops_live_https_authorized():
                    return _print_code("MD08_C3_SYNTHETIC_LIVE_MIX_FORBIDDEN")
                transport = _SyntheticEmptyTransport()
                credentials = KisCredentials("synthetic-appkey", "synthetic-appsecret")
                result = collect_one_window_ops(
                    bundle, key, credentials=credentials,
                    supervisor_permit=permit, transport=transport,
                )
                print(
                    f"MD08C3_STATUS={result.outcome} KEY={key} "
                    f"I={result.inserted} U={result.unchanged} SYNTHETIC=yes"
                )
                return 0
            if not ops_live_https_authorized():
                return _print_code("MD08_C3_OPS_LIVE_NOT_AUTHORIZED")
            if not args.appkey_file or not args.appsecret_file:
                return _print_code("MD08_C3_CREDENTIAL_FILES_REQUIRED")
            credentials = KisCredentials.from_private_files(
                args.appkey_file, args.appsecret_file,
            )
            result = collect_one_window_ops(
                bundle, key, credentials=credentials, supervisor_permit=permit,
            )
            print(
                f"MD08C3_STATUS={result.outcome} KEY={key} "
                f"I={result.inserted} U={result.unchanged}"
            )
            return 0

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
