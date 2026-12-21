"""One-window worker. C1 controller owns shared accounting, intent and MD06 lock."""
import os
import time
from uuid import UUID

from . import md08_f5d_ops as ops
from .md08_f5d_relay import KisConnection, writer
from .md08_f5d_transition import require, Hold


def check_scope(db, run):
    values = run.scope()
    args = values[:5] + values[7:9]
    require(db.execute("SELECT md08_restricted.scope_matches(%s,%s,%s,%s,%s,%s,%s)",
                       args).fetchone() == (True,), "DB_SCOPE")


def persist(db, run, bars, check):
    require(ops.ENABLED, "F5D_OFF")
    inserted = 0
    values = run.scope()
    try:
        with db.transaction():
            check_scope(db, run)
            for bar in bars:
                args = values[:3] + values[7:9] + values[3:5] + (
                    bar.session_date, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.fetched_at)
                result = db.execute("""SELECT md08_restricted.write_bar(
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", args).fetchone()[0]
                require(type(result) is bool, "WRITE_RESULT")
                inserted += int(result)
            check()
            check_scope(db, run)
        return inserted, len(bars)-inserted
    except Exception:
        raise Hold("COMMIT_REVIEW_REQUIRED") from None


def bind_state(store, run):
    job = store.load_job()
    window = store.current_window(run.key)
    require(job.state == "RUNNING" and job.approval_id == run.approval and
            str(job.job_id) == run.job and str(store.current_attempt_id(run.key)) == run.attempt
            and window is not None and (window.start, window.end) == run.scope()[7:9], "STATE")


def collect(run, approval, credentials, password, deadline, snapshot):
    require(ops.ENABLED, "F5D_OFF")
    from .md08_long_history_collector import (
        Md08LongHistoryCollector, bind_pilot_instrument, ops_live_https_authorized,
        ENV_OWNER_APPROVAL_ID,
    )
    from .md08_https_adapter import Md08KisHttpsAdapter
    from .price_quality import validate_reference_batch
    from .price_repository import PriceBarWriteResult

    from .md08_collector_runtime import require_supervisor_permit, verify_runtime_gates
    run.validate()
    require(os.getppid() == 1 and os.geteuid() != 0 and
            not any(k.startswith("FOLIOSENTRY_MD08") and
                    any(marker in k for marker in ("SYNTHETIC", "FIXTURE", "ISOLATED"))
                    for k in os.environ), "WORKER_MODE")
    require(require_supervisor_permit(None, approval=approval).allow_synthetic is False, "PERMIT")
    verify_runtime_gates(approval=approval, require_ops_live=True)
    require(ops_live_https_authorized() and os.getenv("FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED", "no") == "no"
            and os.environ.get(ENV_OWNER_APPROVAL_ID) == approval.approval_id == run.approval,
            "AUTHORIZATION")


    def check():
        require(snapshot() == run.snapshot and time.monotonic() < deadline
                and time.time() < run.expiry, "STALE")

    class GetOnly(Md08KisHttpsAdapter):
        def __call__(self, method, path, headers, params=None, body=None):
            check()
            require(method == "GET" and self.call_count == 0 and body is None, "GET_ONLY")
            return super().__call__(method, path, headers, params, body)

    def record(bars):
        from .md08_f5d_evidence import commit_window
        check()
        return commit_window(paths.md08_progress, store, run, bars,
                             lambda: persist(db, run, bars, check))

    class Restricted(Md08LongHistoryCollector):
        def _default_persist(self, bound, batch, *, now):
            require(bound.key == run.key and batch.instrument == bound.identity, "IDENTITY")
            bars = validate_reference_batch(batch, now=now)
            return PriceBarWriteResult(*record(bars))

        def _default_empty_commit(self):
            record(())

    def resolve(key):
        require(key == run.key, "KEY")
        check_scope(db, run)
        row = db.execute("""SELECT market,exchange_mic,normalized_symbol,currency,active
            FROM public.instrument WHERE id=%s AND EXISTS
            (SELECT 1 FROM public.tracked_instrument WHERE instrument_id=%s)""",
                         (run.instrument, run.instrument)).fetchone()
        require(row is not None, "TRACKING")
        return bind_pilot_instrument(key=key, instrument_id=UUID(run.instrument),
                                     market=row[0], exchange_mic=row[1], symbol=row[2],
                                     currency=row[3], active=row[4])

    resolve.md08c3_db_resolver = True
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool
    from .md08_collector_runtime import build_ops_bundle
    from .md08_path_contracts import container_layout
    paths = container_layout()
    check()
    with writer(password, deadline) as db:
        connected = False

        def creator():
            nonlocal connected
            require(not connected and not db.closed, "RECONNECT")
            connected = True
            return db

        engine = create_engine("postgresql+psycopg://", creator=creator, poolclass=StaticPool,
                               hide_parameters=True, isolation_level="AUTOCOMMIT")
        bundle = build_ops_bundle(md06_dir=paths.kis_shared, progress_dir=paths.md08_progress,
                                  md06_schedule_dir=paths.md06_ro, require_split_roots=True,
                                  session_factory=lambda: Session(engine), approval=approval,
                                  allow_new_token=False, expected_snapshot_digest=run.snapshot)
        controller, store, schedule = bundle.controller, bundle.progress, bundle.schedule_provider
        with controller.execution_lock():
            check()
            bind_state(store, run)
            collector = Restricted(controller=controller, progress_store=store, approval=approval,
                                   resolve_instrument=resolve, session_factory=lambda: db, ops_path=True)
            transport = GetOnly(connection_factory=KisConnection, outbound_enabled=True)
            result = collector.collect_current_window(run.key, credentials=credentials,
                        transport=transport, schedule_provider=schedule, live_enabled=True)
            require(transport.call_count == 1 and result.outcome in
                    ("STORED_AND_ADVANCED", "SHORT_ADVANCED_UNVERIFIED",
                     "AMBIGUOUS_ADVANCED_UNVERIFIED", "EMPTY_ADVANCED_UNVERIFIED"), "OUTCOME")
            return result
