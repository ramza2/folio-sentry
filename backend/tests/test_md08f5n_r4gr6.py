"""R6 offline fault tests. Real local IPC/fork/reap, synthetic SQL only."""
import os
import socket
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from app import md08_f5n_deadline as d, md08_f5n_independent as independent
from app import md08_f5d_transition as tx, md08_f5n_r4g_sql as sql
from app import md08_f5n_r4g_trace as trace, md08_f5n_r4g_checker as checker
from app import md08_f5n_r4g_connect as connect
from app.md08_f5d_evidence import fingerprint


class PhaseDeadlines(TestCase):
    def phase(self):
        c=independent.PhaseCutoff((160.,260.))
        c.advance("refresh",[105.,205.],wall=100.,mono=200.)
        c.advance("forward",[128.,228.],wall=103.,mono=203.)
        return c

    def test_phase_path(self):
        c=self.phase()
        c.advance("handoff",[127.,227.],wall=125.5,mono=225.5)
        c.advance("inverse",[151.,251.],wall=126.5,mono=226.5)
        c.finalize([155.,255.],wall=150.,mono=250.)
        self.assertEqual(c.phase,"final")

    def test_forward_cannot_borrow_inverse(self):
        c=independent.PhaseCutoff((157.,257.))
        c.advance("refresh",[105.,205.],wall=100.,mono=200.)
        with self.assertRaisesRegex(tx.Hold,"INVERSE_RESERVE"):
            c.advance("forward",[128.,228.],wall=103.,mono=203.)

    def test_duplicate_phase(self):
        c=self.phase()
        with self.assertRaises(tx.Hold):c.advance("forward",[128.,228.],wall=104.,mono=204.)

    def test_handoff_extension(self):
        c=self.phase()
        with self.assertRaisesRegex(tx.Hold,"HANDOFF_EXTENSION"):
            c.advance("handoff",[129.,229.],wall=127.,mono=227.)

    def test_expired_phase_cannot_advance(self):
        c=self.phase()
        with self.assertRaises(tx.Hold):c.advance("inverse",[152.,252.],wall=128.,mono=228.)

    def test_final_window_not_sliding(self):
        c=self.phase()
        with self.assertRaises(tx.Hold):c.finalize([134.,234.],wall=128.,mono=228.)

    def test_bad_type(self):
        c=self.phase()
        with self.assertRaises(tx.Hold):c.advance([],[],wall=104.,mono=204.)

    def test_real_parent_stops_blocked_refresh(self):
        wall,mono=time.time(),time.monotonic()
        def work():
            independent.worker_phase_deadline("refresh",time.time()+.45,time.monotonic()+.45)
            time.sleep(20)
            return "1"*64
        before=time.monotonic()
        with self.assertRaises(Exception):
            independent._bounded_work(work,wall+2.8,mono+2.8,
                hard_end=(wall+3,mono+3),phase_updates=True)
        self.assertLess(time.monotonic()-before,1.2)

    def test_real_parent_refresh_result(self):
        wall,mono=time.time(),time.monotonic()
        def work():
            independent.worker_phase_deadline("refresh",time.time()+1,time.monotonic()+1)
            return "2"*64
        self.assertEqual(independent._bounded_work(work,wall+2.8,mono+2.8,
            hard_end=(wall+3,mono+3),phase_updates=True),"2"*64)


class Cursor:
    def __init__(self,rows=None):self.rows=rows;self.description=None if rows is None else ("column",)
    def fetchall(self):return self.rows
    def fetchone(self):return self.rows[0]


class SyntheticDriver:
    def execute(self,stmt,args=None,*,before_dispatch=None):
        if before_dispatch:before_dispatch()
        if stmt=="SELECT pg_try_advisory_xact_lock(80505)":return Cursor([(True,)])
        return Cursor()


class SQLTransport(TestCase):
    def run_session(self,scenario,work,*,deny_commit=False):
        wall,mono=time.time(),time.monotonic()
        def left():return min(wall+20-time.time(),mono+20-time.monotonic())
        def verify(db,program,guard):
            guard()
            if deny_commit:raise tx.Hold("TEST_PRECOMMIT_DRIFT")
        channel,child=sql.launch(lambda sock:sql.serve(sock,SyntheticDriver(),
            {"pid":55,"cluster":"123","generation":"a"*64},"forward",scenario,
            (wall+20,mono+20),left,verify_commit=verify))
        session=sql.ACLSession(channel,child,left,bind_deadline=True)
        session.acl_forward=True
        try:
            self.assertEqual(session.call({"op":"ready"}).fetchone(),(55,"123","a"*64))
            work(session)
        finally:
            session.close()
            self.assertIsNotNone(child.poll())
        return session

    def install(self,session):
        session.execute("BEGIN")
        session.execute("SELECT pg_try_advisory_xact_lock(80505)")
        for statement in tx.INSTALL:session.execute(statement)

    def test_normal_sql_and_reap(self):
        def work(s):
            self.install(s)
            s.execute("COMMIT",before_dispatch=lambda:None)
        self.assertFalse(self.run_session("forward_verified",work).failed)

    def test_lost_real_ipc_ack_trace(self):
        with trace.collect() as t:
            t.phase="forward"
            def work(s):
                trace.note("session_open",s)
                self.install(s)
                with self.assertRaisesRegex(tx.Hold,"SQL_OUTCOME_UNCERTAIN"):
                    s.execute("COMMIT",before_dispatch=lambda:None)
                self.assertTrue(t.fault["fully_dispatched_commit"])
                self.assertTrue(t.fault["acl_commit"])
                self.assertEqual(t.fault["operation"],"commit")
            self.assertTrue(self.run_session("commit_uncertain_inverse_verified",work).failed)

    def test_timeout_and_reap_without_commit(self):
        with patch.object(d,"SQL_MILLISECONDS",150),trace.collect() as t:
            t.phase="forward"
            def work(s):
                trace.note("session_open",s)
                s.execute("BEGIN");s.execute("SELECT pg_try_advisory_xact_lock(80505)")
                with self.assertRaisesRegex(tx.Hold,"SQL_OUTCOME_UNCERTAIN"):s.execute(tx.INSTALL[0])
                self.assertFalse(t.fault["fully_dispatched_commit"])
                self.assertTrue(t.fault["timeout"])
            self.assertTrue(self.run_session("forward_timeout_inverse_verified",work).failed)

    def test_partial_commit_denied(self):
        def work(s):
            s.execute("BEGIN");s.execute("SELECT pg_try_advisory_xact_lock(80505)")
            s.execute(tx.INSTALL[0])
            with self.assertRaises(tx.Hold):s.execute("COMMIT",before_dispatch=lambda:None)
        self.assertTrue(self.run_session("forward_verified",work).failed)

    def test_no_advisory_lock_blocks_mutation(self):
        def work(s):
            s.execute("BEGIN")
            # _admin must read the identity before acquiring the lock.
            s.execute(tx.IDENTITY)
            # The first mutation (CREATE ROLE), not the identity check,
            # must be refused before the advisory lock.
            with self.assertRaises(tx.Hold):s.execute(tx.INSTALL[2])
        self.assertTrue(self.run_session("forward_verified",work).failed)

    def test_unknown_sql_denied(self):
        def work(s):
            with self.assertRaises(tx.Hold):s.execute("SELECT pg_reload_conf()")
        self.assertTrue(self.run_session("forward_verified",work).failed)

    def test_precommit_guard_denied(self):
        def work(s):
            self.install(s)
            with self.assertRaises(tx.Hold):s.execute("COMMIT",before_dispatch=lambda:None)
        self.assertTrue(self.run_session("forward_verified",work,deny_commit=True).failed)

    def test_sql_allowlist_no_reload_or_production_paths(self):
        self.assertNotIn("SELECT pg_reload_conf()",sql.acl_statements())
        self.assertFalse(any("/run/md08-progress" in s for s in sql.acl_statements()))


class MonitorAbsence(TestCase):
    def client(self,*,absent=True,born=None):
        a,b=socket.socketpair()
        self.addCleanup(a.close);self.addCleanup(b.close)
        c=connect.BoundedMonitorClient(a,time.monotonic()+10,"123")
        c.invalid=False;c.info=SimpleNamespace(backend_pid=10)
        c.generation=fingerprint(("123","epoch"))
        def execute(stmt,args=None):
            rows={checker.ADMIN_SQL:("123",10,True,"folio","folio",True,17),
                  checker.MONITOR_SQL:(time.time()-10 if born is None else born,),
                  connect.GENERATION_SQL:("123","epoch"),checker.ABSENT_SQL:(absent,)}
            return connect._Row(rows[stmt])
        c.execute=execute
        return c

    def test_existing_monitor_absence(self):
        c=self.client()
        self.assertTrue(c.prove_absent(11,time.time()-1,time.time()+1,time.monotonic()+1))
        self.assertFalse(c.invalid)

    def test_existing_monitor_requires_actual_absence(self):
        c=self.client(absent=False)
        with self.assertRaisesRegex(tx.Hold,"SESSION_REMAINS"):
            c.prove_absent(11,time.time()-1,time.time()+1,time.monotonic()+1)
        self.assertTrue(c.invalid)

    def test_monitor_must_preexist(self):
        c=self.client(born=time.time())
        with self.assertRaisesRegex(tx.Hold,"NOT_PREEXISTING"):
            c.prove_absent(11,time.time()-1,time.time()+1,time.monotonic()+1)
        self.assertTrue(c.invalid)

    def test_cannot_self_witness(self):
        c=self.client()
        with self.assertRaisesRegex(tx.Hold,"ABSENCE_SCOPE"):
            c.prove_absent(10,time.time()-1,time.time()+1,time.monotonic()+1)

    def test_expired_handoff_invalidates(self):
        c=self.client()
        with self.assertRaises(tx.Hold):
            c.prove_absent(11,time.time()-1,time.time()-1,time.monotonic()-1)
        self.assertTrue(c.invalid)


class SharedEngineSQL(TestCase):
    """Shared reservation/phase/final journal + real fork/SQL wire/child reap.
    DB, monitor observations and config mutations are synthetic; no live path.
    """
    def run_case(self,scenario,*,absence=True,observer=True,history=True):
        from contextlib import contextmanager,nullcontext
        from pathlib import Path
        import tempfile
        import json
        from unittest.mock import Mock
        from app import md08_f5n_transition as n, md08_f5n_r4g_validation as v
        from app import md08_f5n_r4g_lab as lab, md08_f5d_ops as ops
        from app.md08_f5d_evidence import encode
        with tempfile.TemporaryDirectory() as tmp:
            m=Mock();m.root=Path(tmp);m.review_sha="a"*64
            m.manifest={"cluster":"123","scenario":scenario}
            m.review={"sql_generation":"b"*64}
            m.session_unreaped=False;m.budget=None;m.deadline_ready=None
            m.locks.return_value=nullcontext();m.quiet.return_value=True
            def arm():
                wall,mono=time.time(),time.monotonic()
                m.budget=d.Deadline.reserve(wall+59,mono+59,wall-.01,wall=wall,monotonic=mono)
            m.arm_budget.side_effect=arm
            m.require_budget.side_effect=lambda:m.budget.remaining()
            m.select_inverse.side_effect=lambda:m.budget.inverse()
            a,b=socket.socketpair()
            self.addCleanup(a.close);self.addCleanup(b.close)
            monitor=connect.BoundedMonitorClient(a,time.monotonic()+60,"123")
            monitor.invalid=False;monitor.generation="b"*64
            monitor.prove_absent=Mock(return_value=absence)
            @contextmanager
            def write(*args,on_connected=None,**kwargs):
                on_connected(55 if m.budget.phase=="forward" else 56)
                yield SyntheticDriver(),{"pid":55 if m.budget.phase=="forward" else 56,
                                          "cluster":"123","generation":"b"*64}
            boundary=Mock();boundary.mutation_started=False
            def precheck(reserve):reserve();return "plan"
            boundary.precheck.side_effect=precheck
            def install(plan):
                boundary.mutation_started=True
                with sql.owned_acl_session(m,"forward",monitor) as (session,_):
                    SQLTransport.install(self,session)
                    session.execute("COMMIT",before_dispatch=lambda:None)
            boundary.install.side_effect=install
            def inverse(plan):
                with sql.owned_acl_session(m,"inverse",monitor) as (session,_):
                    session.execute("BEGIN")
                    session.execute("SELECT pg_try_advisory_xact_lock(80505)")
                    session.execute("COMMIT",before_dispatch=lambda:None)
                return "VERIFIED"
            boundary.inverse.side_effect=inverse
            def handoff(machine,code):
                if not observer:raise tx.Hold("INDEPENDENT_XID_MISSING")
            def final(machine):
                if not history:raise tx.Hold("HISTORY_DRIFT")
            def attempt(machine):ops.once(m.root/n.ATTEMPT,encode({"run":m.review_sha}))
            # Replace only the unavailable lab resources; retain actual IPC,
            # process exit, timing, scope records and common engine.
            with patch.object(v,"LAB_EXECUTION_READY",True),patch.object(v,"_read",side_effect=lambda p,c:p.read_bytes()), \
                 patch.object(lab,"write_admin",write),patch.object(sql,"precommit"), \
                 patch.object(d,"SQL_MILLISECONDS",150 if "timeout" in scenario else 5000):
                outcome=n._execute_once(m,boundary,attempt,final,before_inverse=handoff)
                self.assertTrue((m.root/n.ATTEMPT).exists())
                with self.assertRaisesRegex(tx.Hold,"TRANSITION_REPLAY"):
                    n._execute_once(m,boundary,attempt,final,before_inverse=handoff)
                self.assertEqual(json.loads((m.root/n.RESULT).read_bytes())["status"],"HOLD")
                if not absence:
                    self.assertTrue(m.session_unreaped)
                    boundary.inverse.assert_not_called()
                    self.assertFalse((m.root/"sql-forward.absence.json").exists())
                elif not observer:
                    boundary.inverse.assert_not_called()
                    self.assertEqual(outcome.inverse,"HOLD_INDEPENDENT_XID_MISSING")
                elif "verified" in scenario and scenario!="forward_verified":
                    self.assertEqual(outcome.inverse,"VERIFIED")
                    self.assertTrue((m.root/"sql-inverse.absence.json").exists())
                elif not history:self.assertEqual(outcome.stage,"FINAL")
                else:self.assertEqual(outcome.status,"PASS_DB_TRANSITION_ONLY")
            return outcome

    def test_shared_forward(self):self.run_case("forward_verified")
    def test_shared_timeout_inverse(self):self.run_case("forward_timeout_inverse_verified")
    def test_shared_lost_commit_inverse(self):self.run_case("commit_uncertain_inverse_verified")
    def test_shared_absence_missing(self):self.run_case("commit_uncertain_inverse_verified",absence=False)
    def test_shared_observer_missing(self):self.run_case("commit_uncertain_inverse_verified",observer=False)
    def test_shared_final_drift(self):self.run_case("forward_verified",history=False)


class ChildPrecommit(TestCase):
    def check_case(self,*,phase="forward",fault=None):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from app import md08_f5n_transition as n, md08_f5n_r4g_lab as lab, md08_f5d_ops as ops
        from app.md08_f5d_evidence import encode
        from unittest.mock import Mock
        run="a"*64
        review={"sql_generation":"b"*64,"db_cid":"c"*64,"baseline_catalog":"d"*64,
                "installed_catalog":"e"*64,"rollback_catalog":"f"*64}
        intent={"review_sha":run,"phase":"acl-install","sql_generation":review["sql_generation"],
                "db_cid":review["db_cid"],"baseline_catalog":review["baseline_catalog"],
                "installed_catalog":review["installed_catalog"],"xid":"123",
                "generation":"1"*64,"reload":1.,"hba":"2"*64,"config_seal":"3"*64}
        ready={"intent":ops.digest(encode(intent)),"objects":"4"*64}
        program=d.SQLProgram();program.begin()
        for stmt in (tx.INSTALL if phase=="forward" else tx.REMOVE):program.statement(stmt,phase)
        db=Mock();db.execute.return_value.fetchone.return_value=("123",)
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            if fault=="intent":intent["db_cid"]="9"*64
            ops.once(root/n.ACL_INTENT,encode(intent));ops.once(root/n.ACL_READY,encode(ready))
            if phase=="inverse":ops.once(root/n.ACL_INVERSE,encode({"ready":ready,
                "review_sha":run if fault!="inverse" else "0"*64,"phase":"acl-inverse"}))
            cat=review["installed_catalog" if phase=="forward" else "rollback_catalog"]
            with patch.object(lab,"loaded_metadata",return_value=("1"*64,"2"*64,2. if fault=="reload" else 1.)), \
                 patch.object(n,"catalog_pin",return_value="0"*64 if fault=="catalog" else cat), \
                 patch.object(n,"acl_object_identity",return_value="4"*64), \
                 patch.object(n,"acl_xact_status",return_value="committed"):
                call=lambda:sql.precommit(db,phase,program,root,review,run,lambda:None,lambda:"3"*64)
                if fault:
                    with self.assertRaises(tx.Hold):call()
                else:call()
    def test_raw_child_forward(self):self.check_case()
    def test_raw_child_inverse(self):self.check_case(phase="inverse")
    def test_raw_child_intent_drift(self):self.check_case(fault="intent")
    def test_raw_child_reload_drift(self):self.check_case(fault="reload")
    def test_raw_child_catalog_drift(self):self.check_case(fault="catalog")
    def test_raw_child_inverse_drift(self):self.check_case(phase="inverse",fault="inverse")


class IndependentCleanup(TestCase):
    def test_peer_precheck_failure_closes_driver(self):
        from app import md08_f5n_r4g_lab_peer as peer
        from unittest.mock import Mock
        connection=Mock()
        with patch.object(peer,"_review",side_effect=tx.Hold("PEER_REVIEW_HOLD")):
            with self.assertRaisesRegex(tx.Hold,"PEER_REVIEW_HOLD"):
                peer.serve_peer(None,{},{},"backend",connection,0,0)
        connection.close.assert_called_once()

    def test_observer_primary_and_cleanup_preserved(self):
        from app import md08_f5n_r4g_observer as observer
        from unittest.mock import Mock
        connection=Mock();connection.close.side_effect=OSError()
        with patch.object(observer,"_serve_commit",side_effect=tx.Hold("OBSERVER_REVIEW_HOLD")):
            with self.assertRaises(checker.CleanupHold) as caught:
                observer.serve_commit(None,{},connection,0,0)
        self.assertEqual(caught.exception.primary_code,"OBSERVER_REVIEW_HOLD")
        connection.close.assert_called_once()
