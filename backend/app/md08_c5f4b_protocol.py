"""F4B1 explicit hosted-CI collector binding; never an operational entrypoint.

Use the existing FD permit, controller, restricted persistence and TLS bridge.
No DB URL fallback, external HTTP, token issuance, or live flag change.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import ssl
import tempfile
import time
from typing import Callable
from unittest.mock import patch

from app.md08_c5f2d3_protocol import FIXTURE_KEY, FIXTURE_SECRET, IsolatedWindowTlsTransport, require_time
from app.md08_c5f3b2_db_tls import open_ci_tls_worker_connection, require_tls_fixture, _ca_identity
from app.md08_c5f2d4_worker_db import DB_NAME
from app.md08_c5f2c2_restricted_db import WORKER_ROLE
from app.md08_c4b_oneshot import OneshotError, ENV_LINKED_SNAPSHOT_DIGEST, ENV_RUN_BUDGET_SECONDS, load_and_bind_linked_snapshot_for_worker
from app.md08_c5c2_host_admission import ENV_HOST_DEADLINE_MONOTONIC, CLEANUP_RESERVE_SECONDS
from app.md08_collector_runtime import (
    RuntimeErrorCode, build_ops_bundle, build_pilot_approval, collect_one_window_ops,
    require_supervisor_permit, resolve_ops_wall_clock,
)
from app.md08_path_contracts import CONTAINER_KIS_STATE, CONTAINER_MD06_RO, CONTAINER_MD08_PROGRESS
from app.md08_progress_store import Md08ProgressStore, STATE_FILE
from app.md08_long_history_collector import CollectorError
from app.kis_readonly import KisCredentials

ENV_PROTOCOL = "FOLIOSENTRY_MD08F4B1_ISOLATED_COLLECTOR_TEST"
ENV_PROGRESS_FAULT = "FOLIOSENTRY_MD08F4B2_PROGRESS_REPLACE_FAULT"
ENV_BOUNDARY_TEST = "FOLIOSENTRY_MD08F4B2_BOUNDARY_TEST"
ENV_CRASH_TEST = "FOLIOSENTRY_MD08F4C1_ISOLATED_CRASH_TEST"
ENV_CRASH_PHASE = "FOLIOSENTRY_MD08F4C1_CRASH_PHASE"
CRASH_PHASES = ("before_commit", "after_commit")
CRASH_MARKER = "f4c1-crash-boundary.json"
CRASH_READY = "f4c1-crash-boundary-ready.json"
RELAY_DIR = Path("/run/md08-relays")
KEY = "KR:005930"
CLOSE_MARKER = "f4b1-close-started.json"


@dataclass(frozen=True, slots=True)
class HostedProtocolFixture:
    """Explicit test harness callbacks, not a live launcher/plugin interface."""
    start: Callable
    assert_ready: Callable
    verify_outcome: Callable
    close: Callable
    progress_fault: bool = False
    crash_phase: str = ""


def require_ci_protocol(*, worker=False):
    try:
        require_tls_fixture()
    except Exception:
        raise RuntimeErrorCode("MD08_F4B1_TLS_FIXTURE_REQUIRED") from None
    if (os.environ.get(ENV_PROTOCOL) != "yes"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.environ.get("FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED") not in (None, "no")
            or os.geteuid() == 0):
        raise RuntimeErrorCode("MD08_F4B1_CI_ONLY")
    if worker and ({name for _, name in socket.if_nameindex()} != {"lo"}
                   or Path("/var/run/docker.sock").exists()
                   or Path("/run/docker.sock").exists()):
        raise RuntimeErrorCode("MD08_F4B1_WORKER_ISOLATION_REQUIRED")


def verify_seeded_job(approval, *, wall):
    require_ci_protocol(worker=True)
    if wall is None:
        raise RuntimeErrorCode("MD08_F4B1_CLOCK_REQUIRED")
    store = Md08ProgressStore(CONTAINER_MD08_PROGRESS, clock=wall)
    job = store.load_job()
    kr, us = store.load_progress(KEY), store.load_progress("US:AAPL")
    if (job.approval_id != approval.approval_id or job.approval_scope != approval.scope
            or job.target_depth != "1Y" or job.state != "RUNNING"
            or kr.windows_done != 0 or us.windows_done != 0
            or kr.next_window_index != 0 or kr.http_intent_phase != "NONE"
            or store.current_window(KEY) is None):
        raise RuntimeErrorCode("MD08_F4B1_SEEDED_JOB_INVALID")
    return store


def publish_crash_boundary(directory: Path, payload: dict):
    """CI-only two-record acknowledgement, independent of buffered stdout.

    The existing _write_once fsyncs the file AND its directory. Do not
    publish the readiness record unless that first write returned. A
    second process must verify both records and the exact marker digest.
    """
    from app.md08_c5d1_watchdog import _write_once
    marker = directory / CRASH_MARKER
    _write_once(marker, payload)
    digest = hashlib.sha256(marker.read_bytes()).hexdigest()
    _write_once(directory / CRASH_READY, {
        "phase": payload["phase"], "boundary_sha256": digest,
    })


def run_worker(approval_id):
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool
    from app.md08_c5d1_watchdog import _write_once

    require_ci_protocol(worker=True)
    fault = os.environ.get(ENV_PROGRESS_FAULT, "")
    if fault not in ("", "yes") or (fault == "yes" and os.environ.get(ENV_BOUNDARY_TEST) != "yes"):
        raise RuntimeErrorCode("MD08_F4B2_FAULT_FLAG_INVALID")
    crash_phase = os.environ.get(ENV_CRASH_PHASE, "")
    if crash_phase and (crash_phase not in CRASH_PHASES or fault
                        or os.environ.get(ENV_CRASH_TEST) != "yes"):
        raise RuntimeErrorCode("MD08_F4C1_CRASH_FLAG_INVALID")
    approval = build_pilot_approval(approval_id)
    permit = require_supervisor_permit(None, approval=approval)
    if not permit.allow_synthetic:
        raise RuntimeErrorCode("MD08_F4B1_SYNTHETIC_PERMIT_REQUIRED")
    wall = resolve_ops_wall_clock()
    store = verify_seeded_job(approval, wall=wall)
    deadline = float(os.environ[ENV_HOST_DEADLINE_MONOTONIC]) - CLEANUP_RESERVE_SECONDS
    require_time(deadline)
    digest = os.environ[ENV_LINKED_SNAPSHOT_DIGEST]
    load_and_bind_linked_snapshot_for_worker(
        projection_dir=CONTAINER_MD06_RO, kis_shared_dir=CONTAINER_KIS_STATE,
        now=wall(), run_budget_seconds=float(os.environ[ENV_RUN_BUDGET_SECONDS]),
        expected_digest=digest,
    )
    window = store.current_window(KEY)
    job = store.load_job()
    attempt = store.current_attempt_id(KEY)
    ca = RELAY_DIR / "kis-ca.crt"
    pin = _ca_identity(ca)
    context = ssl.create_default_context(cafile=str(ca))
    if _ca_identity(ca) != pin or not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        raise RuntimeErrorCode("MD08_F4B1_KIS_CA_INVALID")
    with tempfile.TemporaryFile(mode="w+b") as trace:
        with open_ci_tls_worker_connection(directory=RELAY_DIR, secret_directory=RELAY_DIR,
                                           deadline=deadline) as raw:
            pid = raw.execute("SELECT pg_backend_pid()").fetchone()[0]
            backend_identity = None
            if crash_phase:
                backend_identity = raw.execute(
                    "SELECT pid||'|'||backend_start||'|'||host(client_addr) "
                    "FROM pg_stat_activity WHERE pid=pg_backend_pid()"
                ).fetchone()[0]
            raw.rollback()
            calls = 0

            def crash_boundary(phase):
                # Only the existing sealed isolated worker can reach here.
                # Persist the exact observation, then NEVER commit/advance
                # beyond this boundary even if the test supervisor is lost.
                require_time(deadline)
                publish_crash_boundary(CONTAINER_MD08_PROGRESS, {
                    "phase": phase, "job_id": job.job_id, "attempt_id": attempt,
                    "backend_pid": pid, "backend_identity": backend_identity,
                })
                print("MD08C3_F4C1_CRASH_BOUNDARY=YES", flush=True)
                while time.monotonic() < deadline:
                    time.sleep(.1)
                raise CollectorError("MD08_F4C1_CRASH_FIXTURE_EXPIRED")

            def creator():
                nonlocal calls
                calls += 1
                require_time(deadline)
                if calls != 1 or raw.closed:
                    raise RuntimeErrorCode("MD08_F4B1_DB_RECONNECT_FORBIDDEN")
                return raw

            # StaticPool borrows this one already-authenticated connection.
            # The outer TLS context owns physical close; no pool dispose of raw.
            engine = create_engine(URL.create("postgresql+psycopg",
                       username=WORKER_ROLE, host=str(RELAY_DIR), port=5432, database=DB_NAME),
                       creator=creator, poolclass=StaticPool, hide_parameters=True)
            try:
                with engine.connect() as conn:
                    bundle = build_ops_bundle(
                        md06_dir=CONTAINER_KIS_STATE, progress_dir=CONTAINER_MD08_PROGRESS,
                        md06_schedule_dir=CONTAINER_MD06_RO, require_split_roots=True,
                        session_factory=lambda: Session(bind=conn), approval=approval,
                        allow_new_token=False, outbound_https=False, clock=wall,
                        expected_snapshot_digest=digest, restricted_ci_persistence=True,
                    )
                    transport = IsolatedWindowTlsTransport(directory=RELAY_DIR, key=KEY,
                                    window=window, deadline=deadline, context=context)
                    # Observation only: preserve the actual persistence
                    # implementation and check intent before its commit.
                    original_persist=bundle.collector._persist_batch
                    observed=[]
                    def observe_before_persist(bound,batch,*,now):
                        state=json.loads((CONTAINER_MD08_PROGRESS/STATE_FILE).read_text())
                        current=state["instruments"][KEY]
                        if (state["job"]["job_id"] != job.job_id
                                or current["http_intent_phase"] != "REQUEST_ATTEMPTED"
                                or current["http_intent_attempt_id"] != attempt
                                or current["http_intent_window_index"] != 0
                                or current["windows_done"] != 0):
                            raise RuntimeErrorCode("MD08_F4B1_DURABLE_INTENT_INVALID")
                        # Fresh read of the same host-bound snapshot just
                        # before persistence. No new admission or scope.
                        try:
                            load_and_bind_linked_snapshot_for_worker(
                                projection_dir=CONTAINER_MD06_RO,
                                kis_shared_dir=CONTAINER_KIS_STATE,
                                now=wall(),
                                run_budget_seconds=float(os.environ[ENV_RUN_BUDGET_SECONDS]),
                                expected_digest=digest,
                            )
                        except OneshotError as exc:
                            print("MD08C3_ERROR="+str(exc),flush=True)
                            raise CollectorError("MD08_F4B2_PRECOMMIT_SNAPSHOT_DENIED") from None
                        observed.append(1)
                        if crash_phase == "before_commit":
                            # Real nested INSERT completed, outer transaction
                            # still open. Never issue COMMIT at this boundary.
                            from app import md08_c5f2c2_restricted_db as restricted
                            actual = restricted.persist_restricted_reference_batch
                            def hold_after_insert(*args, **kwargs):
                                result = actual(*args, **kwargs)
                                if result.inserted != 1 or result.unchanged != 0:
                                    raise CollectorError("MD08_F4C1_INSERT_EVIDENCE_INVALID")
                                crash_boundary("before_commit")
                            with patch.object(restricted, "persist_restricted_reference_batch",
                                              hold_after_insert):
                                write = original_persist(bound,batch,now=now)
                        else:
                            write = original_persist(bound,batch,now=now)
                        if crash_phase == "after_commit":
                            if write.inserted != 1 or write.unchanged != 0:
                                raise CollectorError("MD08_F4C1_INSERT_EVIDENCE_INVALID")
                            crash_boundary("after_commit")
                        if fault == "yes":
                            # Actual commit returned; inject a narrowly scoped
                            # failure in the existing atomic progress replace.
                            # The original _save validation/fsync/temp cleanup
                            # code executes; no fake success or data rollback.
                            original_save=bundle.progress._save
                            def fail_advance(state):
                                current=state.instruments[KEY]
                                if current.windows_done != 1 or current.next_window_index != 1:
                                    raise CollectorError("MD08_F4B2_FAULT_BOUNDARY_INVALID")
                                original_replace=os.replace
                                def replace_file(src,dst,*args,**kwargs):
                                    if Path(dst)==CONTAINER_MD08_PROGRESS/STATE_FILE:
                                        print("MD08C3_F4B2_PROGRESS_REPLACE_FAULT=YES",flush=True)
                                        raise OSError(errno.EIO,"synthetic progress replace fault")
                                    return original_replace(src,dst,*args,**kwargs)
                                with patch.object(os,"replace",replace_file):
                                    return original_save(state)
                            bundle.progress._save=fail_advance
                        return write
                    bundle.collector._persist_batch=observe_before_persist
                    result = collect_one_window_ops(bundle, KEY,
                        credentials=KisCredentials(FIXTURE_KEY,FIXTURE_SECRET),
                        supervisor_permit=permit, transport=transport)
                    if (result.inserted != 1 or result.unchanged != 0
                            or result.progress.windows_done != 1
                            or result.progress.http_intent_phase != "NONE"
                            or result.coverage_verified or result.history_end_proven
                            or calls != 1 or observed != [1]):
                        raise RuntimeErrorCode("MD08_F4B1_COLLECTOR_RESULT_INVALID")
                    print("MD08C3_F4B1_REQUEST_ATTEMPTED=YES",flush=True)
                    print("MD08C3_F4B1_COMMIT_ASSERTION=YES",flush=True)
            finally:
                engine.dispose(close=False)
            if raw.closed or calls != 1:
                raise RuntimeErrorCode("MD08_F4B1_CONNECTION_OWNERSHIP_LOST")
            # Trace only libpq termination after all SQL has finished.
            raw.pgconn.trace(trace.fileno())
            _write_once(CONTAINER_MD08_PROGRESS / CLOSE_MARKER, {"backend_pid":pid})
        trace.seek(0)
        terminal=trace.read(4097)
        if len(terminal)>4096 or len(re.findall(rb"\bF\s+4\s+Terminate\b",terminal))!=1:
            raise RuntimeErrorCode("MD08_F4B1_TERMINATE_NOT_OBSERVED")
    print("MD08C3_F4B1_WORKER_CLOSE_COMPLETED=YES",flush=True)
    print("MD08C3_F4B1_LIBPQ_TERMINATE=YES",flush=True)
    print(f"MD08C3_F4B1_BACKEND_PID={pid}",flush=True)
    print("MD08C3_F4B1_PHYSICAL_CONNECTIONS=1",flush=True)
    return 0


if __name__ == "__main__":
    import sys
    try:
        if len(sys.argv)!=2:
            raise RuntimeErrorCode("MD08_F4B1_ARGUMENTS")
        sys.exit(run_worker(sys.argv[1]))
    except Exception as exc:
        code=str(exc)
        if not re.fullmatch(r"MD08_[A-Z0-9_:]+",code):
            code="MD08_F4B1_WORKER_FAILED"
        print("MD08C3_ERROR="+code,flush=True)
        sys.exit(1)
