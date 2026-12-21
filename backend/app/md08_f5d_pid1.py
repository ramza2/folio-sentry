"""Dedicated PID1 and FD-adopted child. No synthetic mode or command overrides."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time

from . import md08_f5d_ops as ops
from .md08_f5d_transition import require


def main():
    require(ops.ENABLED and os.geteuid() != 0, "F5D_OFF")
    from .md08_c4b_oneshot import load_and_bind_linked_snapshot_for_worker, snapshot_digest
    from .md08_c5c2_host_admission import ENV_HOST_DEADLINE_MONOTONIC, bounded_worker_timeout
    from .md08_collector_runtime import (
        build_pilot_approval, merge_isolated_env, run_isolated_worker, seal_supervisor_channel,
        verify_runtime_gates,
    )
    from .md08_path_contracts import container_layout
    from .kis_readonly import KisCredentials
    from .md08_f5d_worker import collect

    directory = Path("/run/md08-relays")
    raw = ops.read(directory / "run.json")
    run = ops.Run(**json.loads(raw))
    run.validate()
    require(run.encode() == raw and run.uid == os.environ["FOLIOSENTRY_MD08_F5D_BINDING"],
            "BINDING")
    deadline = float(os.environ[ENV_HOST_DEADLINE_MONOTONIC])
    require(0 < deadline-time.monotonic() <= 90 and 0 < run.expiry-time.time() <= 600,
            "DEADLINE")
    approval = build_pilot_approval(run.approval)
    verify_runtime_gates(approval=approval, require_ops_live=True)
    paths = container_layout()

    def snapshot():
        return snapshot_digest(load_and_bind_linked_snapshot_for_worker(
            projection_dir=paths.md06_ro, kis_shared_dir=paths.kis_shared,
            now=datetime.now(timezone.utc), run_budget_seconds=90, expected_digest=run.snapshot))

    snapshot()
    if os.getpid() == 1 and len(sys.argv) == 1:
        timeout = bounded_worker_timeout(requested=60, deadline_monotonic=deadline,
                                         now_monotonic=time.monotonic())
        channel = seal_supervisor_channel(approval=approval, allow_synthetic=False)
        env = merge_isolated_env(os.environ, approval=approval, channel=channel)
        result = run_isolated_worker([sys.executable, "-m", "app.md08_f5d_pid1", "child"],
                                     hard_timeout_seconds=timeout, env=env,
                                     pass_fds=(channel.read_fd,))
        require(result.exit_code == 0 and not result.timed_out and result.process_group_exited
                and time.monotonic() < deadline, "WORKER_FAILED")
    else:
        require(sys.argv[1:] == ["child"] and os.getppid() == 1, "CHILD")
        credentials = KisCredentials(ops.read(paths.kis_appkey).decode().strip(),
                                     ops.read(paths.kis_appsecret).decode().strip())
        collect(run, approval, credentials, ops.read(directory/"writer.secret"), deadline, snapshot)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("MD08_F5D_WORKER_HOLD")
        raise SystemExit(1) from None
