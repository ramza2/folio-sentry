"""Offline fault injections only: no PostgreSQL, Docker, credentials or approval."""
from copy import deepcopy
from pathlib import Path
import tempfile
import time
from unittest import TestCase
from unittest.mock import Mock,patch
from types import SimpleNamespace

from app import md08_f5n_r4g_sessions as s, md08_f5n_r4g_checker as c
from app import md08_f5n_r4g_trace as t, md08_f5n_r4g_lab as lab
from app import md08_f5n_r4g_validation as v, md08_f5n_r4g_connect as conn
from app import md08_f5n_deadline as d, md08_f5n_transition as n
from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app.md08_f5d_evidence import encode
import test_md08f5n_r4gr1 as previous
import test_md08f5n_r4g as old

HEX="a"*64


class Ledger(TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ledger=s.Ledger(Path(temp.name)/"ledger",HEX,"123","forward","phase")
        self.review={"cluster":"123"}
        self.monitor=Mock(autocommit=True,info=SimpleNamespace(backend_pid=99))
        self.absent=True
        def query(sql,args=None):
            if sql==c.ADMIN_SQL:return old.Query(("123",99,True,"folio","folio",True,17))
            if sql==c.MONITOR_SQL:return old.Query((self.ledger.begin-10,))
            if sql==c.ABSENT_SQL:return old.Query((self.absent,))
            raise AssertionError(sql)
        self.monitor.execute.side_effect=query

    def reserve(self):
        slot=self.ledger.intent("admin");self.ledger.connected(slot,4)

    def test_known_pid_absence(self):
        self.reserve()
        v=self.ledger.verify(self.monitor,self.review,lambda:1)
        self.assertEqual(v["pids"],[4])
        self.assertEqual(v["monitor_pid"],99)

    def test_connect_intent_without_server_pid_blocks(self):
        self.ledger.intent("admin")
        with self.assertRaisesRegex(tx.Hold,"OPEN_UNKNOWN"):
            self.ledger.verify(self.monitor,self.review,lambda:1)

    def test_backend_still_present(self):
        self.reserve();self.absent=False
        with self.assertRaisesRegex(tx.Hold,"SESSION_REMAINS"):
            self.ledger.verify(self.monitor,self.review,lambda:1)

    def test_pid_duplicate(self):
        self.reserve();slot=self.ledger.intent("backend");self.ledger.connected(slot,4)
        with self.assertRaisesRegex(tx.Hold,"IDENTITY"):
            self.ledger.verify(self.monitor,self.review,lambda:1)

    def test_monitor_pid_cannot_be_owned_pid(self):
        slot=self.ledger.intent("admin");self.ledger.connected(slot,99)
        with self.assertRaisesRegex(tx.Hold,"MONITOR"):
            self.ledger.verify(self.monitor,self.review,lambda:1)

    def test_worker_failure_after_connect_unknown_blocks_inverse(self):
        self.ledger.intent("admin")
        run=Mock(side_effect=tx.Hold("WORKER_TIMEOUT"))
        with self.assertRaises(s.UnsafeSessions) as cm:
            s.guarded_work(self.ledger,self.monitor,self.review,lambda:HEX,time.time()+1,time.monotonic()+1,run)
        self.assertEqual(cm.exception.primary_code,"WORKER_TIMEOUT")
        run.assert_called_once()

    def test_worker_failure_known_absence_preserves_primary(self):
        self.reserve()
        run=Mock(side_effect=tx.Hold("WORKER_TIMEOUT"))
        with self.assertRaisesRegex(tx.Hold,"WORKER_TIMEOUT"):
            s.guarded_work(self.ledger,self.monitor,self.review,lambda:HEX,time.time()+1,time.monotonic()+1,run)
        self.assertTrue(self.ledger.path.with_name("ledger.absence.json").exists())

    def test_success_requires_independent_absence(self):
        self.reserve();self.absent=False
        with self.assertRaises(s.UnsafeSessions):
            s.guarded_work(self.ledger,self.monitor,self.review,lambda:HEX,time.time()+1,time.monotonic()+1,Mock(return_value=HEX))

    def test_worker_cap_reserves_cleanup(self):
        self.reserve();runner=Mock(return_value=HEX);wall,mono=time.time()+2,time.monotonic()+2
        self.assertEqual(s.guarded_work(self.ledger,self.monitor,self.review,lambda:HEX,wall,mono,runner),HEX)
        self.assertEqual(runner.call_args.args[1:],(wall-.25,mono-.25))


class CommitWitness(TestCase):
    def setUp(self):
        self.candidate={"wall":{"forward_work_end":1000.,"inverse_started":1001.},
                        "mono":{"forward_work_end":20.,"inverse_started":21.}}
        self.intent={"xid":"100"}
        self.review={"cluster":"123","sql_generation":HEX}
        self.proof={"peer_observation":{"observed":{"admin_pid":1,"relay_pid":2,"comparison_pid":3}}}
        self.observation={"scope":"INDEPENDENT_PG_XACT_STATUS","cluster":"123","generation":HEX,
            "monitor_pid":9,"xid":"100","intent_sha":ops.digest(encode(self.intent)),"status":"committed",
            "wall":1000.5,"mono":20.5,"production_admission":"HOLD"}
    def check(self):t.verify_commit_observation(self.observation,self.candidate,self.intent,self.proof,self.review)
    def test_exact_committed_xid(self):self.check()
    def test_ipc_only_not_enough(self):
        self.observation={"fully_dispatched_commit":True}
        with self.assertRaises(tx.Hold):self.check()
    def test_aborted_unknown_and_in_progress(self):
        for state in ("aborted","in progress",None):
            with self.subTest(state=state):
                self.observation["status"]=state
                with self.assertRaises(tx.Hold):self.check()
    def test_cross_xid(self):
        self.observation["xid"]="101"
        with self.assertRaises(tx.Hold):self.check()
    def test_after_inverse(self):
        self.observation["wall"]=1002.
        with self.assertRaises(tx.Hold):self.check()
    def test_wrong_generation(self):
        self.observation["generation"]="b"*64
        with self.assertRaises(tx.Hold):self.check()
    def test_monitor_not_peer(self):
        self.observation["monitor_pid"]=2
        with self.assertRaises(tx.Hold):self.check()


class IsolatedBoundary(TestCase):
    def test_concrete_runtime_default_not_ready(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
    def test_no_connection_before_gate(self):
        with patch.object(v,"_guard_manifest",side_effect=tx.Hold("GATE")):
            with self.assertRaisesRegex(tx.Hold,"GATE"):
                with lab.local_admin({},b"",HEX,None,time.monotonic()+3,time.time()+3):pass
    def test_wrong_actual_data_path_rejected(self):
        db=Mock(info=SimpleNamespace(backend_pid=7))
        db.execute.return_value=old.Query(("123",7,17,55432,"/var/lib/postgresql",
            lab.CONFIG+"/postgresql.conf",lab.CONFIG+"/pg_hba.conf","folio","folio",True,"1000.000000"))
        with self.assertRaisesRegex(tx.Hold,"LAB_CLUSTER_IDENTITY"):
            lab.identity(db,{"cluster":"123"},lambda:3)
    def test_actual_pg17_identity(self):
        db=Mock(info=SimpleNamespace(backend_pid=7))
        db.execute.return_value=old.Query(("123",7,17,55432,lab.DATA,
            lab.CONFIG+"/postgresql.conf",lab.CONFIG+"/pg_hba.conf","folio","folio",True,"1000.000000"))
        self.assertEqual(lab.identity(db,{"cluster":"123"},lambda:3)["pid"],7)


class Peer(TestCase):
    def setUp(self):
        self.x=old.Checker();self.x.setUp()
        self.review=self.x.review
        self.proof={"cluster":self.review["cluster"],"generation":HEX,"hba":HEX,"reload":1000.,
                    "started":1000.,"observed":1001.}
        self.proof["peer_observation"]={**previous.PEER,"observed":{
            "cluster":self.review["cluster"],"loaded":[HEX,HEX,1000.],
            "admin_pid":1,"relay_pid":2,"comparison_pid":3,
            "relay_sha":ops.digest(encode(self.review["source"])),
            "comparison_sha":ops.digest(encode(c._comparison(self.review))),"observed_wall":1000.5}}
    def test_actual_peer_witness(self):c.verify_peer_observation(self.proof,self.review)
    def test_old_boolean_not_independent(self):
        self.proof["peer_observation"]=previous.PEER
        with self.assertRaises(tx.Hold):c.verify_peer_observation(self.proof,self.review)
    def test_peer_mismatch(self):
        self.proof["peer_observation"]["observed"]["comparison_sha"]="b"*64
        with self.assertRaises(tx.Hold):c.verify_peer_observation(self.proof,self.review)
    def test_peer_generation_drift(self):
        self.proof["peer_observation"]["observed"]["loaded"][2]=999
        with self.assertRaises(tx.Hold):c.verify_peer_observation(self.proof,self.review)


class Monitor(TestCase):
    def test_arbitrary_query_rejected_before_send(self):
        m=conn.MonitorClient(Mock(),time.monotonic()+1,"123")
        with patch.object(d,"_send") as send:
            with self.assertRaisesRegex(tx.Hold,"MONITOR_QUERY"):m.execute("SELECT 1")
            send.assert_not_called()
    def test_absence_query_fixed_pid(self):
        m=conn.MonitorClient(Mock(),time.monotonic()+1,"123")
        with patch.object(d,"_send") as send,patch.object(d,"_recv",return_value={"row":[True]}):
            self.assertEqual(m.execute(c.ABSENT_SQL,(42,)).fetchone(),(True,))
        self.assertEqual(send.call_args.args[1],{"op":"absent","pid":42,"cluster":"123"})
    def test_wrong_args(self):
        m=conn.MonitorClient(Mock(),time.monotonic()+1,"123")
        with self.assertRaises(tx.Hold):m.execute(c.ABSENT_SQL,("42",))
    def test_concrete_serve_off(self):
        from app import md08_f5n_independent as ind
        with patch.object(ind,"_review") as review:
            with self.assertRaisesRegex(tx.Hold,"LIVE_OFF"):ind.serve_concrete_r4g(HEX,Mock())
            review.assert_not_called()


class ScopeAndArchive(TestCase):
    def test_validation_reservation_not_production(self):
        x=old.ArchivedRun();x.setUp()
        previous_run=x.candidate["run"]
        x.review["approval"]=None
        run=ops.digest(encode(x.review))
        def rewrite(value):
            if type(value) is dict:return {k:rewrite(v) for k,v in value.items()}
            if type(value) is list:return [rewrite(v) for v in value]
            return run if value==previous_run else value
        x.values=rewrite(x.values);x.candidate=rewrite(x.candidate);x.bound=rewrite(x.bound)
        from app import md08_f5n_prearm as p
        x.values[n.ATTEMPT]={"purpose":v.PURPOSE,"run":run,"scenario":"forward_verified","production_admission":"HOLD"}
        x.values[d.FINAL_RECORD]["result_sha"]=ops.digest(encode(x.values[n.RESULT]))
        x.candidate["final_receipts"]={"result":ops.digest(encode(x.values[n.RESULT])),
                                    "observation":ops.digest(encode(x.values[d.FINAL_RECORD]))}
        x.values["forward.root-proof"]["request_sha"]=ops.digest(encode(x.values[p.REQUEST_NAMES["forward"]]))
        w=x.values["forward.root-witness"]
        w["common_sha"]=ops.digest(encode(x.values[p.BUDGET_RECORD]))
        w["phase_sha"]=ops.digest(encode(x.values[d.PHASE_RECORDS["forward"]]))
        rec=x.records();pin=x.pin_for(rec)
        manifest={"purpose":v.PURPOSE,"run":run,"scenario":"forward_verified"}
        self.assertEqual(t._audit_phase_records(x.candidate,rec,expected_pin=pin,review=x.review,
            document=x.doc,bound=x.bound,validation=manifest)["production_admission"],"HOLD")
        with self.assertRaisesRegex(tx.Hold,"RESERVATION"):
            t._audit_phase_records(x.candidate,rec,expected_pin=pin,review=x.review,document=x.doc,bound=x.bound)
        with self.assertRaises(tx.Hold):
            t._audit_phase_records(x.candidate,rec,expected_pin=pin,review=x.review,document=x.doc,
                bound=x.bound,validation={**manifest,"run":"b"*64})

    def bundle(self):
        run=HEX;review={"cluster":"123"}
        candidate={"run":run,"scenario":"forward_verified",
                   "wall":{"reserved":1000.,"forward_work_end":1015.}}
        entries=[]
        values={"forward.root-proof":{"peer_observation":{"observed":{
            "admin_pid":11,"relay_pid":15,"comparison_pid":16}}}}
        for op,roles in (("authorize",()),("phase",("admin","backend","md06","backup","relay","comparison")),
                         ("catalog",("admin",))):
            def record(value):return {"run":run,"cluster":"123","value":value,"production_admission":"HOLD"}
            records={"start.json":record({"begun":1001.,"phase":"forward","operation":op})}
            pids=[]
            for i,role in enumerate(roles,1):
                pid=10+i;pids.append(pid)
                records[str(i)+"-intent.json"]=record({"role":role})
                records[str(i)+"-pid.json"]=record({"pid":pid})
            receipt={"ledger_sha":ops.digest(op.encode()),"content_sha":ops.digest(encode({k:ops.digest(encode(v)) for k,v in records.items()})),
                "run":run,"cluster":"123","phase":"forward","operation":op,"begun":1001.,
                "observed":1002.,"pids":pids,"monitor_pid":99,"scope":"INDEPENDENT_SERVER_PID_ABSENCE",
                "production_admission":"HOLD"}
            entries.append({"records":records,"absence":receipt})
        return {"run":run,"entries":entries,"production_admission":"HOLD"},candidate,values,review

    def test_exact_session_bundle(self):
        t.verify_session_bundle(*self.bundle())
    def test_missing_phase_ledger(self):
        bundle,candidate,values,review=self.bundle();bundle["entries"].pop(1)
        with self.assertRaises(tx.Hold):t.verify_session_bundle(bundle,candidate,values,review)
    def test_missing_connect_pid_even_if_repin(self):
        bundle,candidate,values,review=self.bundle();entry=bundle["entries"][1]
        del entry["records"]["2-pid.json"]
        entry["absence"]["content_sha"]=ops.digest(encode({k:ops.digest(encode(v)) for k,v in entry["records"].items()}))
        with self.assertRaises(tx.Hold):t.verify_session_bundle(bundle,candidate,values,review)
    def test_wrong_peer_pid(self):
        bundle,candidate,values,review=self.bundle()
        values["forward.root-proof"]["peer_observation"]["observed"]["relay_pid"]=77
        with self.assertRaisesRegex(tx.Hold,"BUNDLE_PEER"):
            t.verify_session_bundle(bundle,candidate,values,review)
    def test_worker_failure_primary_cleanup_serialized(self):
        from app.md08_f5n_independent import _bounded_work
        def work():raise c.CleanupHold(tx.Hold("PRIMARY_FAILURE"),["PID_UNKNOWN"])
        with self.assertRaises(c.CleanupHold) as cm:
            _bounded_work(work,time.time()+1,time.monotonic()+1)
        self.assertEqual(cm.exception.primary_code,"PRIMARY_FAILURE")
        self.assertEqual(cm.exception.cleanup_codes,("PID_UNKNOWN",))
